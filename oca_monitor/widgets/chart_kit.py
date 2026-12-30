"""Shared matplotlib styling primitives for the oca_monitor weather/quality stack.

Designed so the same visual language can be lifted into halina (Plotly)
later — colors, alert thresholds and inline-title positioning translate
1:1; only the rendering API differs.
"""
from __future__ import annotations

import bisect
import colorsys
import logging
import math
from typing import Any, List, Optional, Sequence, Tuple

import matplotlib.colors as mcolors
import numpy as np
from matplotlib.artist import Artist
from matplotlib.axes import Axes
from matplotlib.figure import Figure
from matplotlib.offsetbox import AnchoredOffsetbox, TextArea, VPacker
from matplotlib.patches import FancyBboxPatch
from matplotlib.path import Path
from matplotlib.transforms import offset_copy
from matplotlib.ticker import MaxNLocator

logger = logging.getLogger(__name__.rsplit('.')[-1])


# ---- Alert thresholds (mirrored across halina) -----------------------------
# Wind limits come per telescope from tic.config.observatory (see
# wind_speed_thresholds); these two are only the fallback until it arrives.
WIND_WARN_MS = 11.0
WIND_DANGER_MS = 14.0
WIND_SPEED_KEYS = ('observation_stop', 'pointing')  # m/s keys of obs_limits.weather_restrictions.wind
WIND_ZONE_ALPHA = 0.18
WIND_ZONE_CALM_ALPHA = 0.08  # lighter, so a calm night is not washed green

HUMIDITY_WARN_PCT = 70.0
HUMIDITY_DANGER_PCT = 80.0


# ---- Dark-theme palette ----------------------------------------------------
BG_FIGURE = '#181818'
BG_AXES = '#202020'
FG_TEXT = '#e0e0e0'
FG_DIM = '#9a9a9a'
GRID_MAJOR = '#3a3a3a'
GRID_MINOR = '#2a2a2a'
SPINE = '#404040'
BG_TILE = '#2c2c2c'      # live-value tile, a shade lighter than the axes
TILE_EDGE = '#4a4a4a'

COLOR_TODAY = '#5cc4ff'
COLOR_YESTERDAY = '#5a5a5a'  # legacy fallback; new style uses today-colour faded
YESTERDAY_ALPHA = 0.30
COLOR_WIND_ARROW = '#f5fbff'

COLOR_WARN = '#f6ce46'
COLOR_DANGER = '#ea4d3d'
COLOR_WIND_WARN = COLOR_WARN
COLOR_WIND_DANGER = COLOR_DANGER
COLOR_WIND_ORANGE = '#f59e0b'
COLOR_HUMIDITY = '#6ed0a8'
COLOR_HUMIDITY_WARN = COLOR_WARN
COLOR_HUMIDITY_DANGER = COLOR_DANGER
COLOR_PRESSURE = '#c98bd6'
COLOR_TEMPERATURE = '#ffb070'
COLOR_BATTERY = '#7eea90'
COLOR_SOLAR = '#fcb841'
COLOR_LOAD = '#ff8866'
COLOR_OK = '#22c55e'
COLOR_DOME_DANGER = COLOR_DANGER


# ---- Figure / axes setup ---------------------------------------------------

def style_figure(fig: Figure) -> None:
    fig.patch.set_facecolor(BG_FIGURE)


def style_axes(ax: Axes) -> None:
    ax.set_facecolor(BG_AXES)
    for spine in ax.spines.values():
        spine.set_color(SPINE)
    # Brighten the horizontal panel boundaries so adjacent stacked panels
    # are visually separated even with hspace=0.
    for side in ('top', 'bottom'):
        ax.spines[side].set_color('#7a7a7a')
        ax.spines[side].set_linewidth(1.2)
    ax.tick_params(colors=FG_DIM, which='both', labelsize=10)
    ax.grid(True, which='major', color=GRID_MAJOR, linewidth=0.6, alpha=0.7)
    ax.grid(True, which='minor', color=GRID_MINOR, linewidth=0.4, alpha=0.5)


def make_stacked_axes(fig: Figure, n: int) -> List[Axes]:
    """Stack N subplots vertically with shared X and zero inter-axis padding.

    Only the bottom axis displays X tick labels; intermediate axes share
    spines with their neighbours so the stack looks like one continuous
    chart. Returns the axes top-to-bottom.
    """
    fig.clear()
    style_figure(fig)
    if n <= 0:
        return []
    axes = fig.subplots(n, 1, sharex=True, gridspec_kw={'hspace': 0.0})
    if n == 1:
        axes = [axes]
    for ax in axes:
        style_axes(ax)
    for ax in axes[:-1]:
        ax.tick_params(axis='x', which='both', labelbottom=False, length=0)
    # Prune the y-tick labels that would collide across the zero-gap
    # boundary between adjacent panels.
    for i, ax in enumerate(axes):
        if len(axes) == 1:
            break
        if i == 0:
            prune = 'lower'
        elif i == len(axes) - 1:
            prune = 'upper'
        else:
            prune = 'both'
        ax.yaxis.set_major_locator(MaxNLocator(prune=prune, nbins='auto'))
    # Tight margins — both X tick labels and the right-hand twin-axis Y
    # tick labels are pulled inside the chart area by the panel code so we
    # only need a hair of breathing room.
    fig.subplots_adjust(left=0.06, right=0.985, top=0.985, bottom=0.025)
    return list(axes)


def make_grid_axes(fig: Figure, n_rows: int, n_cols: int) -> List[Axes]:
    """Grid of ``n_rows × n_cols`` axes; X shared within each column,
    zero vertical gap, narrow horizontal gap between columns.

    Returned in **row-major** order — panel-placement code typically
    walks them column-major (top-to-bottom of col 0, then col 1) to keep
    each column reading as its own squeezed stack.
    """
    fig.clear()
    style_figure(fig)
    if n_rows <= 0 or n_cols <= 0:
        return []
    raw = fig.subplots(n_rows, n_cols, sharex='col',
                       gridspec_kw={'hspace': 0.0, 'wspace': 0.05})
    # Normalize to 2-D list-of-lists
    if n_rows == 1 and n_cols == 1:
        grid = [[raw]]
    elif n_rows == 1:
        grid = [list(raw)]
    elif n_cols == 1:
        grid = [[ax] for ax in raw]
    else:
        grid = [list(row) for row in raw]
    for row in grid:
        for ax in row:
            style_axes(ax)
    # X labels off everywhere except the bottom row of each column.
    for r in range(n_rows - 1):
        for c in range(n_cols):
            grid[r][c].tick_params(axis='x', which='both',
                                   labelbottom=False, length=0)
    # Prune Y ticks at the boundary so labels of stacked panels in the
    # same column don't collide.
    if n_rows > 1:
        for r in range(n_rows):
            if r == 0:
                prune = 'lower'
            elif r == n_rows - 1:
                prune = 'upper'
            else:
                prune = 'both'
            for c in range(n_cols):
                grid[r][c].yaxis.set_major_locator(
                    MaxNLocator(prune=prune, nbins='auto'))
    fig.subplots_adjust(left=0.06, right=0.985, top=0.985,
                        bottom=0.025, wspace=0.05, hspace=0.0)
    return [grid[r][c] for r in range(n_rows) for c in range(n_cols)]


def inline_title(ax: Axes, text: str, *, side: str = 'left',
                 color: Optional[str] = None) -> None:
    """Pill-style title overlaid in the upper corner of the axes."""
    x, ha = (0.012, 'left') if side == 'left' else (0.988, 'right')
    ax.text(x, 0.94, text, transform=ax.transAxes,
            color=color or FG_TEXT, fontsize=11, fontweight='bold',
            alpha=0.55, va='top', ha=ha,
            bbox=dict(facecolor='#101010', edgecolor='#383838',
                      boxstyle='round,pad=0.3', alpha=0.40),
            zorder=5)


def big_overlay(ax: Axes, *, x: float = 0.99, y: float = 0.55,
                ha: str = 'right', va: str = 'center',
                fontsize: int = 30, alpha: float = 0.55,
                color: Optional[str] = None):
    """Create an empty translucent live-value overlay; returns the Text object.

    Drawn at a high z-order (12) so it sits on top of inline title pills
    even when those pills live on a twin axis that is otherwise rendered
    last.
    """
    return ax.text(
        x, y, '', transform=ax.transAxes,
        ha=ha, va=va, fontsize=fontsize, fontweight='bold',
        color=color or FG_TEXT, alpha=alpha, zorder=12,
    )


def value_tile(ax: Axes, fontsizes: Sequence[int] = (30, 17), *,
               frameon: bool = True) -> Tuple[AnchoredOffsetbox, List[Any]]:
    """Live values stacked right-aligned in one opaque rounded tile; returns ``(tile, texts)``.

    The tile hides the plotted data under it, unlike the translucent ``big_overlay``. ``texts`` are the
    ``Text`` objects (one per font size, top to bottom) to ``set_text``/``set_color``; the tile starts
    in the upper right corner, move it with ``place_tile``. ``frameon=False``: just the stacked values,
    left-aligned at the middle of ``ax`` - for an ``ax`` that is a tile itself (``add_value_tiles``).
    """
    areas = [TextArea('', textprops=dict(fontsize=fs, fontweight='bold', color=FG_TEXT)) for fs in fontsizes]
    tile = AnchoredOffsetbox(
        loc='upper right' if frameon else 'center left',
        child=VPacker(children=areas, align='right' if frameon else 'left', pad=0, sep=1 if frameon else 3),
        bbox_to_anchor=(0.99, 0.97) if frameon else (TILE_PAD_X, 0.45), bbox_transform=ax.transAxes,
        frameon=frameon, pad=0.25, borderpad=0,
    )
    tile.patch.set_boxstyle('round,pad=0.1,rounding_size=0.4')
    tile.patch.set_facecolor(BG_TILE)
    tile.patch.set_edgecolor(TILE_EDGE)
    tile.patch.set_alpha(0.92)
    tile.set_zorder(12)
    ax.add_artist(tile)
    return tile, [a._text for a in areas]   # TextArea has no public accessor for its Text


def place_tile(tile: AnchoredOffsetbox, *, top: bool, y: float = 0.97) -> None:
    """Pin a ``value_tile`` to the upper right (top edge at ``y``) or lower right (bottom edge at ``y``) corner."""
    tile.loc = AnchoredOffsetbox.codes['upper right' if top else 'lower right']
    tile.set_bbox_to_anchor((0.99, y), transform=tile.axes.transAxes)


VALUE_TILE_BG = '#262626'    # the value tiles left of the charts, like the system health tiles
VALUE_TILE_EDGE = '#383838'
VALUE_TILE_FONTSIZE = 20     # big value in a tile (vs 30 over the chart: the tile is narrow)
TILE_LABEL_FONTSIZE = 10     # tile name, value labels
TILE_PAD_X = 0.06            # left margin of the tile text, axes fraction


def add_value_tiles(fig: Figure, axes: Sequence[Axes], width: float = 0.22, side: str = 'left') -> List[Axes]:
    """A column of value tiles on the ``side`` (``'left'`` / ``'right'``) of the stacked ``axes`` (``make_stacked_axes``),
    one per chart, of its height.

    The charts move aside to make room (``width`` = figure fraction of the tile column); a tile is an axes without
    ticks, drawn as a rounded box - put the chart name (``tile_title``) and the live values (``big_overlay``,
    ``value_tile``) into it. Returns the tiles, in the order of ``axes``.
    """
    gap = 0.004
    if side == 'right':     # the twin-axis (right) tick labels are inside the charts, a gap is enough
        fig.subplots_adjust(right=1.0 - width - 0.008)
        x0 = 1.0 - width
    else:                   # room for the y tick labels left of the charts
        fig.subplots_adjust(left=width + 0.05)
        x0 = gap
    tiles = []
    for ax in axes:
        pos = ax.get_position()
        tile = fig.add_axes([x0, pos.y0 + gap, width - gap, pos.height - 2 * gap])
        tile.set_axis_off()
        tile.add_patch(FancyBboxPatch((0, 0), 1, 1, transform=tile.transAxes, clip_on=False,
                                      boxstyle='round,pad=0,rounding_size=0.04',
                                      facecolor=VALUE_TILE_BG, edgecolor=VALUE_TILE_EDGE, linewidth=1.5))
        tiles.append(tile)
    return tiles


def tile_title(tile: Axes, text: str) -> None:
    """Chart name in the upper left corner of a value tile, small dim capitals like the system health tiles."""
    tile.text(TILE_PAD_X, 0.93, text.upper(), transform=tile.transAxes, ha='left', va='top',
              fontsize=TILE_LABEL_FONTSIZE + 1, fontweight='bold', color=FG_DIM)


def tile_label(tile: Axes, text: str, *, y: float, above_pt: float) -> None:
    """Small dim name of a value in a tile, ``above_pt`` points above the middle (``y``) of that value."""
    trans = offset_copy(tile.transAxes, fig=tile.figure, y=above_pt, units='points')
    tile.text(TILE_PAD_X, y, text.upper(), transform=trans, ha='left', va='bottom',
              fontsize=TILE_LABEL_FONTSIZE, fontweight='bold', color=FG_DIM)


def _drop_path() -> Path:
    """Water drop: a circle below, the tangents from it up to the tip."""
    r, cy = 0.55, -0.3
    a = np.radians(np.linspace(25, -205, 40))   # the circle between the two tangent points, round the bottom
    return Path([(0.0, 1.0)] + list(zip(r * np.cos(a), cy + r * np.sin(a))) + [(0.0, 1.0)], closed=True)


def _battery_path() -> Path:
    """Upright battery: body and the terminal on top."""
    return Path([(-0.5, -1.0), (0.5, -1.0), (0.5, 0.82), (0.2, 0.82), (0.2, 1.0), (-0.2, 1.0), (-0.2, 0.82),
                 (-0.5, 0.82), (-0.5, -1.0)], closed=True)


# Emoji (💧 🔋) are not in the matplotlib font (DejaVu), so these two are drawn; ☀ ⚡ ▲ ▼ are glyphs there.
TILE_ICONS = {'drop': _drop_path(), 'battery': _battery_path()}


def tile_icon_text(tile: Axes, icon: str, *, y: float, fontsize: float, color: str = FG_TEXT):
    """A drawn icon (``TILE_ICONS``) of the text height and a value right of it, on a line of a value tile (middle
    at ``y``). Returns ``(icon, text)``; ``icon`` is a Line2D marker, ``set_color`` / ``set_visible`` it like the text."""
    size = fontsize * 0.95
    icon_trans = offset_copy(tile.transAxes, fig=tile.figure, x=size / 2, units='points')
    text_trans = offset_copy(tile.transAxes, fig=tile.figure, x=size + fontsize * 0.35, units='points')
    marker, = tile.plot([TILE_PAD_X], [y], linestyle='none', marker=TILE_ICONS[icon], markersize=size,
                        color=color, transform=icon_trans, clip_on=False, zorder=12)
    text = tile.text(TILE_PAD_X, y, '', transform=text_trans, ha='left', va='center',
                     fontsize=fontsize, fontweight='bold', color=color, zorder=12)
    return marker, text


def format_hour_xaxis(ax: Axes, *, x_min: float = 0.0, x_max: float = 24.0) -> None:
    """Hour ticks 0–24 with labels pulled INSIDE the chart area to save vertical space."""
    ax.set_xlim(x_min, x_max)
    ax.set_xticks(range(int(x_min), int(x_max) + 1, 3))
    ax.set_xticks(range(int(x_min), int(x_max) + 1, 1), minor=True)
    ax.tick_params(axis='x', which='major', direction='in', length=5,
                   pad=-14, labelsize=10, colors=FG_DIM)
    ax.tick_params(axis='x', which='minor', direction='in', length=3,
                   colors=FG_DIM)


def decimate_xy(x, y, max_points: int = 1500):
    """Bin (x, y) to at most ``max_points`` points by mean over equal-width index bins.

    Cheap-O(N) downsample for matplotlib lines whose underlying series is
    much denser than the rendering surface. Smoothing should happen
    BEFORE this call — decimation only controls visual point density.
    """
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    n = x.size
    if n <= max_points or max_points <= 0:
        return x, y
    edges = np.linspace(0, n, max_points + 1, dtype=int)
    out_x = np.empty(max_points)
    out_y = np.empty(max_points)
    for i in range(max_points):
        lo, hi = edges[i], edges[i + 1]
        if hi > lo:
            out_x[i] = x[lo:hi].mean()
            out_y[i] = y[lo:hi].mean()
        else:
            out_x[i] = x[lo]
            out_y[i] = y[lo]
    return out_x, out_y


def gaussian_filter1d(values, sigma: float = 3.0):
    """Stand-alone 1-D Gaussian-kernel smoother (mirrors
    ``scipy.ndimage.gaussian_filter1d`` so we can drop the scipy dep).

    Reflects edges to keep the output length equal to the input.
    """
    a = np.asarray(values, dtype=float)
    n = a.size
    if sigma <= 0 or n == 0:
        return a
    radius = max(1, int(np.ceil(4.0 * sigma)))
    if radius >= n:
        radius = max(1, n - 1)
    x = np.arange(-radius, radius + 1, dtype=float)
    kernel = np.exp(-0.5 * (x / sigma) ** 2)
    kernel /= kernel.sum()
    padded = np.pad(a, radius, mode='edge')
    return np.convolve(padded, kernel, mode='valid')[:n]


def running_mean(values, window: int = 11):
    """Centred moving average; reflects edges to avoid ramp artefacts.

    Returns the input untouched when ``window <= 1`` or there is too little
    data to smooth meaningfully. Window is forced odd so the smoothed value
    is centred on its source sample.
    """
    a = np.asarray(values, dtype=float)
    n = a.size
    if window <= 1 or n == 0:
        return a
    w = min(window, n)
    if w % 2 == 0:
        w += 1
    if w <= 1:
        return a
    pad = w // 2
    padded = np.pad(a, pad, mode='edge')
    kernel = np.ones(w) / w
    return np.convolve(padded, kernel, mode='valid')[:n]


# ---- Time-binned series ----------------------------------------------------
#
# Time-domain binning + smoothing pipeline. Panels that plot
# hour-of-day telemetry append samples to a TimeBinSeries (O(1)) and
# at render time materialize per-bin (mean, min, max) and smooth with
# ``time_smooth_bins`` whose sigma is expressed in minutes. The result
# is shape-stable: more samples fill in empty bins rather than
# reshaping the curve, and smoothness is independent of telemetry
# rate.

BIN_WIDTH_S = 60.0   # default 60-second bins on a 24-hour axis
DAY_HOURS = 24.0


class TimeBinSeries:
    """Fixed-grid time-binned series on a 24-hour axis.

    Anchor: the bin index is computed purely from ``hour_of_day``,
    so a TimeBinSeries instance is implicitly tied to ONE calendar
    day (today OR yesterday — the panel keeps two of them).

    Each bin tracks ``(count, sum, min, max)``. ``mean``/``mn``/``mx``
    properties materialize numpy arrays with NaN where ``count == 0``,
    so a gap in the telemetry shows as a gap in the chart instead of
    being filled by extrapolation or interpolation.
    """

    def __init__(self, bin_width_s: float = BIN_WIDTH_S):
        self.bin_width_s = float(bin_width_s)
        self.n = int(round(DAY_HOURS * 3600.0 / self.bin_width_s))
        self._sum = np.zeros(self.n, dtype=np.float64)
        self._cnt = np.zeros(self.n, dtype=np.int32)
        self._min = np.full(self.n, np.inf, dtype=np.float64)
        self._max = np.full(self.n, -np.inf, dtype=np.float64)

    def append(self, hour_of_day: float, value: float) -> None:
        if not np.isfinite(value):
            return
        if not (0.0 <= hour_of_day < DAY_HOURS):
            return
        idx = int(hour_of_day * 3600.0 / self.bin_width_s)
        if idx >= self.n:
            idx = self.n - 1
        self._sum[idx] += value
        self._cnt[idx] += 1
        if value < self._min[idx]:
            self._min[idx] = value
        if value > self._max[idx]:
            self._max[idx] = value

    def reset(self) -> None:
        self._sum.fill(0.0)
        self._cnt.fill(0)
        self._min.fill(np.inf)
        self._max.fill(-np.inf)

    def has_data(self) -> bool:
        return bool(self._cnt.any())

    @property
    def centres(self) -> np.ndarray:
        """Bin-centre x-positions in hour-of-day."""
        return (np.arange(self.n) + 0.5) * self.bin_width_s / 3600.0

    @property
    def mean(self) -> np.ndarray:
        out = np.full(self.n, np.nan, dtype=np.float64)
        mask = self._cnt > 0
        np.divide(self._sum, self._cnt, out=out, where=mask)
        return out

    @property
    def mn(self) -> np.ndarray:
        return np.where(self._cnt > 0, self._min, np.nan)

    @property
    def mx(self) -> np.ndarray:
        return np.where(self._cnt > 0, self._max, np.nan)


def time_smooth_bins(values, sigma_minutes: float,
                     bin_width_s: float = BIN_WIDTH_S):
    """Gaussian-smooth a binned series along the TIME axis.

    σ is in minutes (physical) so the smoothness is independent of bin
    width and telemetry density. NaN bins (empty) are mask-aware: the
    kernel divides by the convolved validity mask, so a gap surfaces
    as NaN in the output rather than getting filled by extrapolation.
    """
    a = np.asarray(values, dtype=np.float64)
    n = a.size
    if n == 0 or sigma_minutes <= 0:
        return a.copy()
    sigma_bins = max(0.5, sigma_minutes * 60.0 / bin_width_s)
    radius = int(np.ceil(sigma_bins * 3.0))
    if radius < 1:
        return a.copy()
    if radius >= n:
        radius = n - 1
    k = np.arange(-radius, radius + 1, dtype=np.float64)
    kernel = np.exp(-0.5 * (k / sigma_bins) ** 2)
    kernel /= kernel.sum()
    valid = np.isfinite(a).astype(np.float64)
    filled = np.where(np.isfinite(a), a, 0.0)
    num = np.convolve(filled, kernel, mode='same')
    den = np.convolve(valid, kernel, mode='same')
    out = np.full(n, np.nan, dtype=np.float64)
    np.divide(num, den, out=out, where=den > 1e-9)
    return out


# ---- Zone bands ------------------------------------------------------------

_WIND_LIMITS_PATH = ('obs_limits', 'weather_restrictions', 'wind')


def _sub_dict(node: Any, path: Sequence[str]) -> dict:
    """``node[path[0]][path[1]]...`` when every step is a dict, else ``{}``."""
    for key in path:
        if not isinstance(node, dict):
            return {}
        node = node.get(key)
    return node if isinstance(node, dict) else {}


def _wind_speed(value: Any) -> Optional[float]:
    """``value`` as a finite, positive speed; ``None`` when it is not one."""
    if isinstance(value, bool):  # float(True) == 1.0 would pass as a limit
        return None
    try:
        speed = float(value)
    except (TypeError, ValueError):
        return None
    return speed if math.isfinite(speed) and speed > 0 else None


def wind_speed_thresholds(nats_cfg: Any) -> List[float]:
    """Sorted, de-duplicated wind-speed limits of all telescopes in ``tic.config.observatory``.

    A telescope's limits are its ``observatory.obs_limits`` merged over
    ``site.global.obs_limits`` (telescope keys win); with no telescopes the
    global limits stand alone. Until the config is available the
    ``WIND_WARN_MS`` / ``WIND_DANGER_MS`` fallback is returned.
    """
    cfg = _sub_dict(nats_cfg, ('config',))
    global_wind = _sub_dict(cfg, ('site', 'global', *_WIND_LIMITS_PATH))
    effective = {
        tel: {**global_wind, **_sub_dict(tel_cfg, ('observatory', *_WIND_LIMITS_PATH))}
        for tel, tel_cfg in _sub_dict(cfg, ('telescopes',)).items()
    } or {'global': global_wind}
    speeds = set()
    for source, wind in effective.items():
        for key in WIND_SPEED_KEYS:
            if key not in wind:
                continue
            speed = _wind_speed(wind[key])
            if speed is None:
                logger.warning(f'Invalid wind speed limit {source}.{key}={wind[key]!r} — skipped')
            else:
                speeds.add(round(speed, 2))
    return sorted(speeds) or [WIND_WARN_MS, WIND_DANGER_MS]


def telescope_wind_limits(nats_cfg: Any, tel: str) -> Tuple[Optional[float], Optional[float]]:
    """(observation_stop, pointing) wind limits [m/s] of one telescope from ``tic.config.observatory``: its
    ``observatory.obs_limits`` merged over ``site.global.obs_limits``, as in ``wind_speed_thresholds``; ``None``
    for a limit that is missing or invalid (also before the config arrives)."""
    cfg = _sub_dict(nats_cfg, ('config',))
    wind = {**_sub_dict(cfg, ('site', 'global', *_WIND_LIMITS_PATH)),
            **_sub_dict(cfg, ('telescopes', tel, 'observatory', *_WIND_LIMITS_PATH))}
    return _wind_speed(wind.get('observation_stop')), _wind_speed(wind.get('pointing'))


def telescope_pixel_scale(nats_cfg: Any, tel: str) -> Optional[float]:
    """Camera pixel scale [arcsec/px] of one telescope from ``tic.config.observatory``; ``None`` when it is missing
    or invalid (also before the config arrives)."""
    camera = _sub_dict(nats_cfg, ('config', 'telescopes', tel, 'observatory', 'components', 'camera'))
    try:
        scale = float(camera.get('pixel_scale'))
    except (TypeError, ValueError):
        return None
    return scale if 0 < scale < float('inf') else None


_WIND_PALETTE = mcolors.LinearSegmentedColormap.from_list(
    'wind_zones', [COLOR_OK, COLOR_WIND_ORANGE, COLOR_DANGER])


def wind_zone_colors(n: int) -> List[str]:
    """Colours of the ``n + 1`` zones cut by ``n`` thresholds: green, graded bands, red.

    Inner bands sample the palette evenly inside (0, 1), so none repeats the
    pure green or red of the outer zones.
    """
    if n <= 0:
        return []
    return [mcolors.to_hex(_WIND_PALETTE(i / n)) for i in range(n + 1)]


def wind_zone_index(thresholds: Sequence[float], speed: float) -> int:
    """Zone of ``speed`` among sorted ``thresholds``: 0 below the first, ``len`` at or above the last."""
    return bisect.bisect_right(thresholds, speed)


def zone_boundary_color(band_color) -> Tuple[float, float, float]:
    """Same hue as the band, more saturated and lighter, so the edge reads on the dark theme."""
    h, l, s = colorsys.rgb_to_hls(*mcolors.to_rgb(band_color))
    return colorsys.hls_to_rgb(h, min(l + 0.15, 0.85), max(s, 0.85))


def wind_zone_bands(ax: Axes, thresholds: Sequence[float], *, top: float = 35.0,
                    fill: bool = True) -> List[Artist]:
    """Draw green → … → red zones with boundary lines; return the artists so they can be redrawn.
    ``fill=False``: the boundary lines only (the wind chart since 2026-11-12)."""
    if not thresholds:
        return []
    t = sorted(thresholds)
    colors = wind_zone_colors(len(t))
    edges = [0.0, *t, max(top, 2.0 * t[-1])]
    artists: List[Artist] = [
        ax.axhspan(lo, hi, color=color, linewidth=0, zorder=0,
                   alpha=WIND_ZONE_CALM_ALPHA if i == 0 else WIND_ZONE_ALPHA)
        for i, (lo, hi, color) in enumerate(zip(edges, edges[1:], colors))
    ] if fill else []
    # each boundary takes the hue of the zone it opens: marks the step, not a rainbow
    artists += [ax.axhline(y, color=zone_boundary_color(color), linewidth=1.0 if fill else 1.4,
                           alpha=0.8 if fill else 0.9, zorder=1)
                for y, color in zip(t, colors[1:])]
    return artists


def humidity_zone_bands(ax: Axes) -> None:
    ax.axhspan(HUMIDITY_WARN_PCT, HUMIDITY_DANGER_PCT,
               color=COLOR_HUMIDITY_WARN, alpha=0.15, linewidth=0, zorder=0)
    ax.axhspan(HUMIDITY_DANGER_PCT, 100.0,
               color=COLOR_HUMIDITY_DANGER, alpha=0.20, linewidth=0, zorder=0)


# ---- Compass-direction utilities ------------------------------------------

def circular_diff_deg(a: float, b: float) -> float:
    """Smallest absolute angular distance between two compass headings, in [0, 180]."""
    d = abs((a - b) % 360.0)
    return d if d <= 180.0 else 360.0 - d


def vector_mean_deg(degrees: Sequence[float]) -> Optional[float]:
    """Vector-average of compass headings (handles wrap at 0/360)."""
    if not len(degrees):
        return None
    rad = np.deg2rad(degrees)
    s = float(np.sin(rad).mean())
    c = float(np.cos(rad).mean())
    if s == 0.0 and c == 0.0:
        return None
    return math.degrees(math.atan2(s, c)) % 360.0


def bin_directions(times: Sequence[float], dirs: Sequence[float],
                   *, x_min: float = 0.0, x_max: float = 24.0,
                   n_bins: int = 12) -> Tuple[List[float], List[float]]:
    """Bin (time, dir) into equal-width buckets, return (centers, mean_dirs) for non-empty bins."""
    if not len(times):
        return [], []
    edges = np.linspace(x_min, x_max, n_bins + 1)
    arr_t = np.asarray(times, dtype=float)
    arr_d = np.asarray(dirs, dtype=float)
    centers: List[float] = []
    means: List[float] = []
    for lo, hi in zip(edges[:-1], edges[1:]):
        mask = (arr_t >= lo) & (arr_t < hi)
        if not mask.any():
            continue
        m = vector_mean_deg(arr_d[mask].tolist())
        if m is None:
            continue
        centers.append(0.5 * (lo + hi))
        means.append(m)
    return centers, means


def compass_to_uv(headings_deg: Sequence[float], *,
                  flow_to: bool = True) -> Tuple[np.ndarray, np.ndarray]:
    """Convert compass headings to (U, V) unit vectors.

    Wind direction is reported as "from" (meteorological convention). With
    ``flow_to=True`` the returned vectors point in the direction the wind is
    going to — matching the windy.com visual convention where arrowheads
    indicate flow.
    """
    arr = np.asarray(headings_deg, dtype=float)
    if flow_to:
        arr = (arr + 180.0) % 360.0
    # compass θ (0=N, clockwise) → math angle (0=E, ccw): 90 − θ
    rad = np.deg2rad(90.0 - arr)
    return np.cos(rad), np.sin(rad)


# ---- Telescope colour lookup ----------------------------------------------

# Fallbacks used only until ``tic.config.observatory`` arrives. Mirror the
# real ``style.color`` values published by the observatory config so the
# initial paint is already correct; once nats_cfg loads, panels re-stamp
# their lines with the live values via ``restamp_telescope_colors``.
_FALLBACK_TELESCOPE_COLORS = {
    'wk06': '#14AD4E',
    'zb08': '#0082E8',
    'jk15': '#67F4F5',
    'wg25': '#FF8C00',
    'iris': '#FF2F13',
    'sim':  '#808080',
    'dev':  '#FF00FF',
}


# Photometric-band marker colours (mirrors halina's ChartBuilder).
PHOT_FILTER_COLORS = {
    'V': '#22c55e',
    'B': '#3b82f6',
    'Ic': '#ef4444',
    'I': '#ef4444',
    'R': '#f97316',
    'U': '#a855f7',
    'g': '#38bdf8',
    'r': '#ef4444',
    'i': '#ec4899',
}


def telescope_color(main_window, tel: str) -> str:
    cfg = getattr(main_window, 'nats_cfg', None) or {}
    try:
        return cfg['config']['telescopes'][tel]['observatory']['style']['color']
    except (KeyError, TypeError):
        return _FALLBACK_TELESCOPE_COLORS.get(tel, '#9a9a9a')


def blend_colors(c1, c2, t: float = 0.5):
    """Linear mix of two colors. ``t=0`` → c1, ``t=1`` → c2.

    Accepts any colour matplotlib understands (hex, name, RGB tuple).
    Returned as an RGB tuple (matplotlib accepts these directly).
    """
    from matplotlib.colors import to_rgb
    r1, g1, b1 = to_rgb(c1)
    r2, g2, b2 = to_rgb(c2)
    return (r1 * (1 - t) + r2 * t,
            g1 * (1 - t) + g2 * t,
            b1 * (1 - t) + b2 * t)
