"""Weather/conditions dashboard page.

A configurable stack of squeezed time-series charts sharing a single X
axis. Panel selection is driven by the ``charts`` page parameter from
``settings.toml``; permanent panels (``wind``) are forced to be present.

Defaults render three panels: wind (today + yesterday + alert bands +
windy.com-style direction arrows along the bottom), humidity+pressure
(twin-axis) and temperature. Optional panels add per-telescope
dome/wind alignment and FWHM tracking, both colour-coded by telescope
config from ``tic.config.observatory``.
"""
from __future__ import annotations

import datetime
import logging
import math as _math
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
from PyQt6 import QtCore, QtGui  # imported before matplotlib so qt_compat picks PyQt6
from PyQt6.QtWidgets import QFrame, QHBoxLayout, QLabel, QVBoxLayout, QWidget
from astropy.time import Time as AstropyTime
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg as FigureCanvas
from matplotlib.figure import Figure
from matplotlib.ticker import FormatStrFormatter, MaxNLocator
from qasync import asyncSlot
from serverish.base import dt_ensure_datetime, dt_from_array
from serverish.base.task_manager import create_task
from serverish.messenger import Messenger, get_reader

from oca_monitor.utils.ephem_ocm import next_sun_alt_event, sun_alt_deg
from oca_monitor.widgets import chart_kit as ck

logger = logging.getLogger(__name__.rsplit('.')[-1])


# ----------------------------------------------------------------------------
# Ephemeris helper (kept inline; used only for the header label)
# ----------------------------------------------------------------------------

def _ephemeris_parts() -> Tuple[str, float, str]:
    """Return ``(local_time_hms, sun_alt_deg, utc_hms)`` for the OCM site."""
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    return (
        time.strftime('%H:%M:%S', time.localtime()),
        sun_alt_deg(now_utc),
        now_utc.strftime('%H:%M:%S'),
    )


# ----------------------------------------------------------------------------
# Panels
# ----------------------------------------------------------------------------

def _pressure_hpa(p: float) -> float:
    """Davis ``pressure_Pa`` -> hPa; some messages already carry hPa (as in ``_HumidityPressurePanel``)."""
    return p / 100.0 if p > 10000 else p


def _tile_name(title: str) -> str:
    """'Wind  [m/s]' -> 'Wind': a chart title without its units, for a value tile."""
    return title.split('[')[0].strip()


class _Panel:
    """Base class for one row of the squeezed chart stack."""

    title: str = ''
    title_side: str = 'left'   # ``'left'`` or ``'right'`` — pin the inline title pill

    needs_weather_history: bool = False
    needs_power_history: bool = False
    needs_water_history: bool = False
    needs_faststat: bool = False
    needs_zdf: bool = False
    needs_zero_monitor: bool = False
    needs_clouds: bool = False
    needs_dome_state: bool = False
    needs_mount_az: bool = False

    # Which 'last'-callback feed this panel reads its overlay from:
    # ``'weather'`` → ``telemetry.weather.davis``;
    # ``'power'`` → ``telemetry.power.data-manager``;
    # ``None`` → no live overlay.
    live_subject_kind: Optional[str] = None

    def __init__(self) -> None:
        self.ax = None  # type: Optional[Any]
        self.tile_ax = None  # value tile beside the chart (value_tiles): name + live values, set before init_axes
        self._overlay = None
        self._dirty = False

    def init_axes(self, ax) -> None:
        self.ax = ax
        ax.set_zorder(2)
        if self.tile_ax is not None:
            ck.tile_title(self.tile_ax, self.tile_title())
        elif self.title:
            ck.inline_title(ax, self.title, side=self.title_side)

    def tile_title(self) -> str:
        """Chart name for the value tile, without the units - the values carry them. A second series (``title_right``)
        is named over its own value (``_value_overlay(label=...)``)."""
        return _tile_name(self.title)

    def render(self) -> None:
        """Pull data → smooth → set_data → autoscale.

        Subclasses doing heavy per-sample work override this and only
        flip ``self._dirty`` from their data hooks. The widget calls
        ``render()`` on dirty panels at the throttled redraw rate, so
        even a flood of NATS history replays costs O(N) per render
        rather than O(N²) cumulative."""
        pass

    # Live-value overlay — subclasses opt in by calling _add_overlay() in
    # init_axes and overriding format_overlay().
    def _add_overlay(self, ax, **kwargs) -> None:
        self._overlay = self._value_overlay(ax, **kwargs)

    def _value_overlay(self, ax, *, label: str = '', tile_fontsize: Optional[int] = None, **kwargs):
        """``ck.big_overlay`` over the chart ``ax``, or opaque in the value tile when there is one - left-aligned, with
        ``label`` (small, like the tile name) over it. The label stays when ``show_values = false`` hides the value."""
        if self.tile_ax is None:
            return ck.big_overlay(ax, **kwargs)
        y = 0.06 + 0.78 * kwargs.pop('y', 0.55)     # the tile name is on top
        fontsize = tile_fontsize or ck.VALUE_TILE_FONTSIZE
        kwargs.update(x=ck.TILE_PAD_X, y=y, ha='left', alpha=1.0, fontsize=fontsize)
        if label:
            ck.tile_label(self.tile_ax, _tile_name(label), y=y, above_pt=fontsize * 0.75)
        return ck.big_overlay(self.tile_ax, **kwargs)

    def format_overlay(self, msm: dict) -> Optional[str]:
        return None

    def alert_color(self, msm: dict) -> Optional[str]:
        """Return ``COLOR_WARN`` / ``COLOR_DANGER`` if an alert applies, else ``None``."""
        return None

    def on_live_summary(self, msm: dict) -> None:
        if self._overlay is None:
            return
        try:
            text = self.format_overlay(msm)
        except (KeyError, TypeError, ValueError):
            text = None
        if text is None:
            return
        self._overlay.set_text(text)
        self._overlay.set_color(self.alert_color(msm) or ck.FG_TEXT)

    # Default no-ops; subclasses override.
    def on_weather(self, hour: float, ts: datetime.datetime, msm: dict,
                   *, is_yesterday: bool) -> None: ...

    def on_power(self, hour: float, ts: datetime.datetime, msm: dict,
                 *, is_yesterday: bool) -> None: ...

    def on_water(self, hour: float, ts: datetime.datetime, msm: dict,
                 *, is_yesterday: bool) -> None: ...

    def on_midnight_rollover(self) -> None:
        """Today→yesterday at UTC midnight. Override on weather/power panels."""
        ...

    def on_session_reset(self) -> None:
        """Wipe panel state for a new observing session. Override on
        pipeline-driven panels (FWHM, Quality, PhotZero); the widget
        invokes this at OCM sunset so each night starts fresh."""
        ...

    def on_faststat(self, tel: str, hour: float, raw: dict) -> None: ...

    def on_zdf(self, tel: str, hour: float, content: dict) -> None: ...

    def on_zero_monitor(self, tel: str, hour: float, data: dict) -> None: ...

    def on_clouds(self, hour: float, data: dict) -> None: ...

    def on_dome_state(self, tel: str, shutter_open: Optional[bool]) -> None: ...

    def on_mount_az(self, tel: str, az_deg: float, hour: float) -> None: ...


class _SimpleSeriesPanel(_Panel):
    """Today + yesterday line panel — wind, temperature, humidity, etc."""

    needs_weather_history = True

    live_subject_kind = 'weather'

    # Smoothing σ (minutes, time-domain) and envelope toggles. Subclasses
    # / factory callers override via constructor kwargs.
    DEFAULT_SIGMA_MIN = 3.0

    def __init__(self, *, measurement_key: str, y_label: str,
                 today_color: str,
                 y_min: Optional[float] = None, y_max: Optional[float] = None,
                 y_min_initial: Optional[float] = None,
                 y_max_initial: Optional[float] = None,
                 reject_above: Optional[float] = None,
                 reject_below: Optional[float] = None,
                 zone_drawer=None,
                 sigma_minutes: Optional[float] = None,
                 show_envelope_today: bool = True,
                 show_envelope_yesterday: bool = False,
                 envelope_alpha: float = 0.18,
                 overlay_unit: Optional[str] = None,
                 overlay_format: str = '{:.1f}',
                 warn_above: Optional[float] = None,
                 danger_above: Optional[float] = None,
                 warn_below: Optional[float] = None,
                 danger_below: Optional[float] = None,
                 convert=None) -> None:
        super().__init__()
        self.measurement_key = measurement_key
        self.convert = convert      # raw measurement -> plotted value (e.g. Pa -> hPa); None: as is
        self.title = y_label
        self.today_color = today_color
        self.y_min = y_min
        self.y_max = y_max
        # Sticky bounds: autoscale may grow the range past these, but never
        # shrink below them. Lets a fresh chart start at a sensible scale
        # instead of zooming into reading noise around the first sample.
        self.y_min_initial = y_min_initial
        self.y_max_initial = y_max_initial
        self.reject_above = reject_above
        self.reject_below = reject_below
        self.zone_drawer = zone_drawer
        self.sigma_minutes = float(
            sigma_minutes if sigma_minutes is not None else self.DEFAULT_SIGMA_MIN)
        self.show_envelope_today = bool(show_envelope_today)
        self.show_envelope_yesterday = bool(show_envelope_yesterday)
        self.envelope_alpha = float(envelope_alpha)
        self.overlay_unit = overlay_unit
        self.overlay_format = overlay_format
        self.warn_above = warn_above
        self.danger_above = danger_above
        self.warn_below = warn_below
        self.danger_below = danger_below
        # Time-binned storage — replaces the old per-sample lists. One
        # bin series for today, one for yesterday; midnight rollover
        # swaps them.
        self._bin_today = ck.TimeBinSeries()
        self._bin_yesterday = ck.TimeBinSeries()
        self._line_today = None
        self._line_yesterday = None
        self._fill_today = None
        self._fill_yesterday = None

    def _value(self, msm: dict) -> float:
        """The measurement from a Davis message, converted; raises KeyError / TypeError / ValueError."""
        v = float(msm[self.measurement_key])
        return self.convert(v) if self.convert is not None else v

    def alert_color(self, msm):
        try:
            v = self._value(msm)
        except (KeyError, TypeError, ValueError):
            return None
        if self.danger_above is not None and v >= self.danger_above:
            return ck.COLOR_DANGER
        if self.danger_below is not None and v <= self.danger_below:
            return ck.COLOR_DANGER
        if self.warn_above is not None and v >= self.warn_above:
            return ck.COLOR_WARN
        if self.warn_below is not None and v <= self.warn_below:
            return ck.COLOR_WARN
        return None

    def init_axes(self, ax) -> None:
        super().init_axes(ax)
        if self.zone_drawer is not None:
            self.zone_drawer(ax)
        # Yesterday: same colour, faded, thin line — better than dots when the
        # underlying signal is slow-moving (humidity, pressure, temperature).
        self._line_yesterday, = ax.plot([], [], '-', color=self.today_color,
                                        alpha=ck.YESTERDAY_ALPHA, linewidth=1.0,
                                        zorder=2, label='Yesterday')
        self._line_today, = ax.plot([], [], '-', color=self.today_color,
                                    linewidth=1.5, zorder=4, label='Today')
        if self.y_min is not None or self.y_max is not None:
            ax.set_ylim(self.y_min if self.y_min is not None else ax.get_ylim()[0],
                        self.y_max if self.y_max is not None else ax.get_ylim()[1])
        elif self.y_min_initial is not None or self.y_max_initial is not None:
            cur_lo, cur_hi = ax.get_ylim()
            ax.set_ylim(
                self.y_min_initial if self.y_min_initial is not None else cur_lo,
                self.y_max_initial if self.y_max_initial is not None else cur_hi)
        if self.overlay_unit is not None:
            self._add_overlay(ax)

    def format_overlay(self, msm):
        if self.overlay_unit is None:
            return None
        v = self._value(msm)
        return f"{self.overlay_format.format(v)} {self.overlay_unit}"

    def _accepts(self, value: float) -> bool:
        if self.reject_above is not None and value > self.reject_above:
            return False
        if self.reject_below is not None and value < self.reject_below:
            return False
        return True

    def render(self) -> None:
        if not self._dirty or self.ax is None:
            return
        self._render_one(self._bin_today, self._line_today,
                         is_yesterday=False)
        self._render_one(self._bin_yesterday, self._line_yesterday,
                         is_yesterday=True)
        if self.y_min is None and self.y_max is None:
            self.ax.relim()
            self.ax.autoscale_view(scalex=False, scaley=True)
            if self.y_min_initial is not None or self.y_max_initial is not None:
                cur_lo, cur_hi = self.ax.get_ylim()
                new_lo = (cur_lo if self.y_min_initial is None
                          else min(cur_lo, self.y_min_initial))
                new_hi = (cur_hi if self.y_max_initial is None
                          else max(cur_hi, self.y_max_initial))
                if (new_lo, new_hi) != (cur_lo, cur_hi):
                    self.ax.set_ylim(new_lo, new_hi)
        self._dirty = False

    def _render_one(self, bins: 'ck.TimeBinSeries', line, *,
                    is_yesterday: bool) -> None:
        """Bin → time-domain smooth → set_data on the line, plus
        optional min/max envelope as a fill_between recreated each render."""
        if line is None or not bins.has_data():
            return
        xs = bins.centres
        ys = ck.time_smooth_bins(bins.mean, sigma_minutes=self.sigma_minutes,
                                 bin_width_s=bins.bin_width_s)
        line.set_data(xs, ys)
        envelope_on = (
            self.show_envelope_yesterday if is_yesterday
            else self.show_envelope_today)
        attr = '_fill_yesterday' if is_yesterday else '_fill_today'
        old = getattr(self, attr)
        if old is not None:
            try:
                old.remove()
            except (ValueError, AttributeError):
                pass
            setattr(self, attr, None)
        if envelope_on:
            lo = ck.time_smooth_bins(bins.mn, sigma_minutes=self.sigma_minutes,
                                     bin_width_s=bins.bin_width_s)
            hi = ck.time_smooth_bins(bins.mx, sigma_minutes=self.sigma_minutes,
                                     bin_width_s=bins.bin_width_s)
            alpha = (self.envelope_alpha * 0.6) if is_yesterday else self.envelope_alpha
            setattr(self, attr,
                    self.ax.fill_between(xs, lo, hi, color=self.today_color,
                                         alpha=alpha, linewidth=0, zorder=2))

    def on_weather(self, hour, ts, msm, *, is_yesterday) -> None:
        try:
            value = self._value(msm)
        except (KeyError, TypeError, ValueError):
            return
        if not self._accepts(value):
            return
        target = self._bin_yesterday if is_yesterday else self._bin_today
        target.append(hour, value)
        self._dirty = True

    def on_midnight_rollover(self) -> None:
        # Yesterday inherits today's bins wholesale; today resets.
        self._bin_today, self._bin_yesterday = ck.TimeBinSeries(), self._bin_today
        self._dirty = True


class _WindPanel(_SimpleSeriesPanel):
    """Wind speed + direction-arrow strip along the bottom.

    Line: the 10-minute mean (``wind_10min_ms``); dots (2026-11-12): the instant wind of every Davis message
    (``wind_ms``, ~1/min), today only - gusts above the mean are seen at once. The limits are lines only (no filled
    zones); the direction arrows have their own strip under the zero line (``ARROW_STRIP`` of the y range), so the
    chart does not run over them; whole-number y ticks (labels like "17.5" were cut at the panel edge).

    Live value (2026-11-18): the 10 min mean big (readable across the room), the instant wind smaller under it as
    "gust ..." (the old translucent "5.2 (8.1)" was hard to read and ambiguous), both in one opaque tile, coloured
    by the mean's zone (the limits are for the mean only). The tile sits in the upper right corner while the mean is
    below ``TILE_FLIP_MS``, above it in the lower right - away from where the line runs. With a value tile left of the
    chart (``value_tiles``) the values are there instead, the direction on a line of its own.
    """

    ARROW_STRIP = 0.14      # share of the y range below 0 for the direction arrows
    TILE_FLIP_MS = 12.0     # mean wind [m/s] from which the value tile moves to the bottom

    def __init__(self) -> None:
        super().__init__(
            measurement_key='wind_10min_ms',
            y_label='Wind  [m/s]',
            today_color=ck.COLOR_TODAY,
            y_min=0.0, y_max=None,
            reject_above=ck.WIND_DANGER_MS * 3.0,
            reject_below=0.0,
            zone_drawer=None,
            sigma_minutes=1.0,   # wind: keep gusts; only smooth out reading noise
        )
        # fallback limits until tic.config.observatory arrives (on_observatory_config)
        self._thresholds: List[float] = ck.wind_speed_thresholds(None)
        self._zone_colors: List[str] = ck.wind_zone_colors(len(self._thresholds))
        self._zone_artists: List[Any] = []
        self._last_summary: Optional[dict] = None  # re-coloured when the limits change
        self._dir_x: List[float] = []
        self._dir_d: List[float] = []
        self._quiver = None
        self._gust_x: List[float] = []      # instant wind (wind_ms), today
        self._gust_v: List[float] = []
        self._dots = None
        self._overlay_tile = None           # '_overlay*' name: hidden with the others by show_values = false
        self._tile_mean = None
        self._tile_gust = None
        self._tile_dir = None               # value tile only; over the chart the direction follows the mean

    def init_axes(self, ax) -> None:
        super().init_axes(ax)
        self._draw_zones()
        if self.tile_ax is not None:
            self._overlay_tile, (label, self._tile_mean, self._tile_gust, self._tile_dir) = ck.value_tile(
                self.tile_ax, fontsizes=(ck.TILE_LABEL_FONTSIZE, ck.VALUE_TILE_FONTSIZE, 12, 14), frameon=False)
            label.set_text('AVERAGE')
            label.set_color(ck.FG_DIM)
        else:
            self._overlay_tile, (self._tile_mean, self._tile_gust) = ck.value_tile(ax, fontsizes=(30, 17))
        self._dots, = ax.plot([], [], '.', color=self.today_color, markersize=2.5, alpha=0.55, zorder=3)

    def render(self) -> None:
        if self._dots is not None and self._dirty:
            self._dots.set_data(self._gust_x, self._gust_v)
        super().render()

    def on_observatory_config(self, nats_cfg: dict) -> None:
        self._thresholds = ck.wind_speed_thresholds(nats_cfg)
        self._zone_colors = ck.wind_zone_colors(len(self._thresholds))
        if self.ax is None:
            return  # init_axes will draw with the new limits
        self._draw_zones()
        self._refresh_arrows()  # arrows sit at a fixed fraction of the new y-range
        if self._last_summary is not None:
            self.on_live_summary(self._last_summary)  # don't wait ~1 min for Davis to re-colour the value

    def on_live_summary(self, msm: dict) -> None:
        self._last_summary = msm
        if self._overlay_tile is None:
            return
        try:
            mean = float(msm['wind_10min_ms'])
            text = self.format_overlay(msm) if self._tile_dir is None else f"{mean:.1f} m/s"
        except (KeyError, TypeError, ValueError):
            return
        try:
            gust = f"gust {float(msm['wind_ms']):.1f} m/s"
        except (KeyError, TypeError, ValueError):
            gust = ''
        color = self.alert_color(msm) or ck.FG_TEXT    # the limits are for the mean only - the gust takes its colour
        self._tile_mean.set_text(text)
        self._tile_mean.set_color(color)
        self._tile_gust.set_text(gust)
        self._tile_gust.set_color(color)
        if self._tile_dir is not None:     # in the value tile: nothing to move away from
            try:
                self._tile_dir.set_text(f"dir {int(msm['wind_dir_deg'])}°")
            except (KeyError, TypeError, ValueError):
                self._tile_dir.set_text('')
            self._tile_dir.set_color(color)
            return
        if mean < self.TILE_FLIP_MS:
            ck.place_tile(self._overlay_tile, top=True)
        else:   # bottom edge just above the direction-arrow strip
            ck.place_tile(self._overlay_tile, top=False, y=self.ARROW_STRIP / (1 + self.ARROW_STRIP) + 0.03)

    def _draw_zones(self) -> None:
        """(Re)draw the wind zones and fit the y-axis to the highest limit; safe to repeat."""
        for artist in self._zone_artists:
            try:
                artist.remove()
            except (ValueError, AttributeError):
                pass
        self._zone_artists = ck.wind_zone_bands(self.ax, self._thresholds, fill=False)
        top = max(15.0, self._thresholds[-1] * 1.4)
        self.ax.set_ylim(-self.ARROW_STRIP * top, top)
        step = 5 if top <= 30 else 10
        self.ax.set_yticks(list(range(0, int(top) + 1, step)))
        self._zone_artists.append(self.ax.axhline(0, color='#555555', linewidth=0.8, zorder=1))

    def alert_color(self, msm) -> Optional[str]:
        """Colour of the zone the current wind is in; default text colour in the calm zone."""
        try:
            v = float(msm[self.measurement_key])
        except (KeyError, TypeError, ValueError):
            return None
        zone = ck.wind_zone_index(self._thresholds, v) if _math.isfinite(v) else 0
        return self._zone_colors[zone] if zone else None

    def format_overlay(self, msm):
        wind = float(msm['wind_10min_ms'])
        wdir = int(msm['wind_dir_deg'])
        return f"{wind:.1f} m/s   {wdir:>3d}°"     # the instant wind ("gust") is _overlay_gust, under it

    def on_weather(self, hour, ts, msm, *, is_yesterday) -> None:
        super().on_weather(hour, ts, msm, is_yesterday=is_yesterday)
        if is_yesterday:
            return
        try:
            v = float(msm['wind_ms'])
            if 0.0 <= v < ck.WIND_DANGER_MS * 3.0:
                self._gust_x.append(hour)
                self._gust_v.append(v)
                self._dirty = True
                if len(self._gust_x) > 4000:
                    self._gust_x, self._gust_v = self._gust_x[-3000:], self._gust_v[-3000:]
        except (KeyError, TypeError, ValueError):
            pass
        try:
            d = float(msm['wind_dir_deg'])
        except (KeyError, TypeError, ValueError):
            return
        if not 0.0 <= d <= 360.0:
            return
        self._dir_x.append(hour)
        self._dir_d.append(d)
        # cap memory at ~1 day's worth even if the reader replays history.
        if len(self._dir_x) > 4000:
            self._dir_x = self._dir_x[-3000:]
            self._dir_d = self._dir_d[-3000:]
        self._refresh_arrows()

    def _refresh_arrows(self) -> None:
        ax = self.ax
        if ax is None:
            return
        centers, means = ck.bin_directions(self._dir_x, self._dir_d, n_bins=24)
        if not centers:
            return
        u, v = ck.compass_to_uv(means, flow_to=True)
        # Slightly higher than the panel floor; short shaft + chunky head
        # reads cleanly even on top of the wind speed line.
        y_lo, y_hi = ax.get_ylim()
        y_arrow = y_lo / 2 if y_lo < 0 else y_lo + 0.10 * (y_hi - y_lo)     # middle of the strip under 0
        ys = np.full_like(u, y_arrow, dtype=float)
        if self._quiver is not None:
            try:
                self._quiver.remove()
            except (ValueError, AttributeError):
                pass
        # Narrow elongated triangle so the heading reads at a glance
        # (headlength > headwidth ⇒ pointy, not isoceles-blunt).
        self._quiver = ax.quiver(
            centers, ys, u, v,
            angles='uv', scale_units='inches', scale=5.0,
            width=0.0085, headwidth=3.2, headlength=5.5, headaxislength=4.8,
            color=ck.COLOR_WIND_ARROW, alpha=0.65, zorder=5, pivot='middle',
            linewidth=0.4, edgecolor='#1a1a1a',
        )

    def on_midnight_rollover(self) -> None:
        super().on_midnight_rollover()
        self._dir_x, self._dir_d = [], []
        self._gust_x, self._gust_v = [], []
        if self._dots is not None:
            self._dots.set_data([], [])
        if self._quiver is not None:
            try:
                self._quiver.remove()
            except (ValueError, AttributeError):
                pass
            self._quiver = None


class _HumidityPressurePanel(_Panel):
    """Humidity (semi-transparent area, left axis) + pressure (line, right axis).

    Both signals are slow-moving; we apply a centred running mean to clean
    up reading noise before drawing. Yesterday is rendered as a faded line
    in the same colour as today (no scatter dots) — the variant from the
    earlier draft that the user preferred.
    """

    needs_weather_history = True
    live_subject_kind = 'weather'

    title = 'Humidity  [%]'
    title_right = 'Pressure  [hPa]'

    SIGMA_HUM_MIN = 5.0     # humidity drifts on minutes-scale
    SIGMA_PRES_MIN = 10.0   # pressure changes very slowly
    SHOW_ENVELOPE_HUM = True
    SHOW_ENVELOPE_PRES = True
    # OCM at 2800 m sits at ~720 hPa; weather rarely takes it outside this
    # band. Sticky bounds keep the right axis sane on a fresh chart instead
    # of letting matplotlib autoscale onto a 0.1 hPa span around the first
    # sample. Real excursions still grow the range.
    PRES_INITIAL_LO = 715.0
    PRES_INITIAL_HI = 730.0

    def __init__(self, *, warn_pct: float = 70.0,
                 danger_pct: float = 75.0) -> None:
        super().__init__()
        self.warn_pct = float(warn_pct)
        self.danger_pct = float(danger_pct)
        self.ax_p = None
        # Time-binned storage. Humidity and pressure each get their own
        # today + yesterday bin series.
        self._h_today = ck.TimeBinSeries()
        self._h_yest = ck.TimeBinSeries()
        self._p_today = ck.TimeBinSeries()
        self._p_yest = ck.TimeBinSeries()
        self._line_h_today = None
        self._line_h_yest = None
        self._fill_h_today = None
        self._fill_h_envelope = None
        self._line_p_today = None
        self._line_p_yest = None
        self._fill_p_envelope = None

    def init_axes(self, ax) -> None:
        super().init_axes(ax)
        ck.humidity_zone_bands(ax)
        ax.set_ylim(0, 100)
        ax.set_yticks([0, 25, 50, 75, 100])
        # Humidity (left axis) — yesterday as faded line, today thin and clean.
        self._line_h_yest, = ax.plot([], [], '-', color=ck.COLOR_HUMIDITY,
                                     alpha=ck.YESTERDAY_ALPHA, linewidth=0.9,
                                     zorder=2)
        self._line_h_today, = ax.plot([], [], '-', color=ck.COLOR_HUMIDITY,
                                      linewidth=1.3, zorder=4)
        # Pressure twin axis — transparent face so humidity zones show through;
        # tick labels pulled INSIDE the chart so they're not clipped at the
        # right edge of the figure.
        self.ax_p = ax.twinx()
        self.ax_p.set_facecolor('none')
        self.ax_p.grid(False)
        self.ax_p.tick_params(axis='y', direction='in', length=4, pad=-4,
                              labelsize=9, colors=ck.COLOR_PRESSURE)
        for label in self.ax_p.get_yticklabels():
            label.set_horizontalalignment('right')
        for side in ('top', 'bottom', 'left'):
            self.ax_p.spines[side].set_visible(False)
        self.ax_p.spines['right'].set_color(ck.COLOR_PRESSURE)
        self._line_p_yest, = self.ax_p.plot([], [], '-', color=ck.COLOR_PRESSURE,
                                            alpha=ck.YESTERDAY_ALPHA,
                                            linewidth=0.9, zorder=2)
        self._line_p_today, = self.ax_p.plot([], [], '-', color=ck.COLOR_PRESSURE,
                                             linewidth=1.3, zorder=4)
        self.ax_p.set_ylim(self.PRES_INITIAL_LO, self.PRES_INITIAL_HI)
        # Right-hand title pill on parent axes so live overlays paint over it.
        if self.tile_ax is None:    # else in the value tile (tile_title)
            ck.inline_title(ax, self.title_right, side='right', color=ck.COLOR_PRESSURE)
        # Live overlay split between the two metrics, both rendered in
        # the parent axes so colour/alpha logic stays unified.
        self._overlay_h = self._value_overlay(ax, x=0.99, y=0.72, color=ck.COLOR_HUMIDITY)
        self._overlay_p = self._value_overlay(ax, x=0.99, y=0.32, color=ck.COLOR_PRESSURE, label=self.title_right)

    def alert_color(self, msm):
        try:
            hum = float(msm['humidity'])
        except (KeyError, TypeError, ValueError):
            return None
        if hum >= self.danger_pct:
            return ck.COLOR_DANGER
        if hum >= self.warn_pct:
            return ck.COLOR_WARN
        return None

    def on_live_summary(self, msm) -> None:
        try:
            hum = int(msm['humidity'])
            pres = float(msm['pressure_Pa'])
            if pres > 10000:
                pres = pres / 100.0
        except (KeyError, TypeError, ValueError):
            return
        col_h = self.alert_color(msm) or ck.COLOR_HUMIDITY
        if self._overlay_h is not None:
            self._overlay_h.set_text(f"{hum} %")
            self._overlay_h.set_color(col_h)
        if self._overlay_p is not None:
            self._overlay_p.set_text(f"{pres:.0f} hPa")

    def render(self) -> None:
        if not self._dirty or self.ax is None:
            return
        # ---- Humidity (left axis) ----
        self._render_today_hum()
        self._render_yest_hum()
        # ---- Pressure (twin axis) ----
        self._render_today_pres()
        self._render_yest_pres()
        self._update_pres_ylim()
        self._dirty = False

    def _update_pres_ylim(self) -> None:
        """Keep pressure y-range = sticky-bounds ∪ data-extent.

        Initial bounds (PRES_INITIAL_LO/HI) are always honoured so a fresh
        chart never zooms onto a 0.1-hPa-wide span around the first sample;
        unusually low/high pressure expands the range further but never
        shrinks it.
        """
        if self.ax_p is None:
            return
        lo = self.PRES_INITIAL_LO
        hi = self.PRES_INITIAL_HI
        for bins in (self._p_today, self._p_yest):
            if not bins.has_data():
                continue
            arr = ck.time_smooth_bins(bins.mean,
                                      sigma_minutes=self.SIGMA_PRES_MIN,
                                      bin_width_s=bins.bin_width_s)
            finite = arr[np.isfinite(arr)]
            if finite.size:
                lo = min(lo, float(finite.min()) - 1.0)
                hi = max(hi, float(finite.max()) + 1.0)
        cur_lo, cur_hi = self.ax_p.get_ylim()
        if (lo, hi) != (cur_lo, cur_hi):
            self.ax_p.set_ylim(lo, hi)

    @staticmethod
    def _remove(artist):
        if artist is not None:
            try:
                artist.remove()
            except (ValueError, AttributeError):
                pass

    def _render_today_hum(self) -> None:
        bins = self._h_today
        if not bins.has_data():
            return
        xs = bins.centres
        ys = ck.time_smooth_bins(bins.mean, sigma_minutes=self.SIGMA_HUM_MIN,
                                 bin_width_s=bins.bin_width_s)
        if self._line_h_today is not None:
            self._line_h_today.set_data(xs, ys)
        # Filled-area-from-zero for humidity (visual identity for this panel)
        self._remove(self._fill_h_today)
        self._fill_h_today = self.ax.fill_between(
            xs, 0, ys, color=ck.COLOR_HUMIDITY, alpha=0.18,
            linewidth=0, zorder=3)
        # Min/max variability envelope (toggleable)
        self._remove(self._fill_h_envelope)
        self._fill_h_envelope = None
        if self.SHOW_ENVELOPE_HUM:
            lo = ck.time_smooth_bins(bins.mn, sigma_minutes=self.SIGMA_HUM_MIN,
                                     bin_width_s=bins.bin_width_s)
            hi = ck.time_smooth_bins(bins.mx, sigma_minutes=self.SIGMA_HUM_MIN,
                                     bin_width_s=bins.bin_width_s)
            self._fill_h_envelope = self.ax.fill_between(
                xs, lo, hi, color=ck.COLOR_HUMIDITY, alpha=0.10,
                linewidth=0, zorder=2)

    def _render_yest_hum(self) -> None:
        bins = self._h_yest
        if self._line_h_yest is None or not bins.has_data():
            return
        xs = bins.centres
        ys = ck.time_smooth_bins(bins.mean, sigma_minutes=self.SIGMA_HUM_MIN,
                                 bin_width_s=bins.bin_width_s)
        self._line_h_yest.set_data(xs, ys)

    def _render_today_pres(self) -> None:
        bins = self._p_today
        if self._line_p_today is None or self.ax_p is None or not bins.has_data():
            return
        xs = bins.centres
        ys = ck.time_smooth_bins(bins.mean, sigma_minutes=self.SIGMA_PRES_MIN,
                                 bin_width_s=bins.bin_width_s)
        self._line_p_today.set_data(xs, ys)
        self._remove(self._fill_p_envelope)
        self._fill_p_envelope = None
        if self.SHOW_ENVELOPE_PRES:
            lo = ck.time_smooth_bins(bins.mn, sigma_minutes=self.SIGMA_PRES_MIN,
                                     bin_width_s=bins.bin_width_s)
            hi = ck.time_smooth_bins(bins.mx, sigma_minutes=self.SIGMA_PRES_MIN,
                                     bin_width_s=bins.bin_width_s)
            self._fill_p_envelope = self.ax_p.fill_between(
                xs, lo, hi, color=ck.COLOR_PRESSURE, alpha=0.10,
                linewidth=0, zorder=2)

    def _render_yest_pres(self) -> None:
        bins = self._p_yest
        if self._line_p_yest is None or not bins.has_data():
            return
        xs = bins.centres
        ys = ck.time_smooth_bins(bins.mean, sigma_minutes=self.SIGMA_PRES_MIN,
                                 bin_width_s=bins.bin_width_s)
        self._line_p_yest.set_data(xs, ys)

    def on_weather(self, hour, ts, msm, *, is_yesterday) -> None:
        try:
            hum = float(msm['humidity'])
        except (KeyError, TypeError, ValueError):
            hum = None
        try:
            pres_pa = float(msm['pressure_Pa'])
            pres = pres_pa / 100.0 if pres_pa > 10000 else pres_pa
        except (KeyError, TypeError, ValueError):
            pres = None

        if hum is not None and 0.0 <= hum <= 100.0:
            (self._h_yest if is_yesterday else self._h_today).append(hour, hum)
            self._dirty = True
        if pres is not None and 600.0 < pres < 1100.0:
            (self._p_yest if is_yesterday else self._p_today).append(hour, pres)
            self._dirty = True

    def on_midnight_rollover(self) -> None:
        self._h_today, self._h_yest = ck.TimeBinSeries(), self._h_today
        self._p_today, self._p_yest = ck.TimeBinSeries(), self._p_today
        self._dirty = True


class _PowerPanel(_Panel):
    """Battery SOC (area, left axis) + Solar / Load (right axis).

    Stream: ``telemetry.power.data-manager``
    Fields read:
      - ``state_of_charge`` (% 0-100) — battery
      - ``pv_power`` (W) — solar generation; ``-2147483648`` is the
        modbus int32-min sentinel meaning "no reading"
      - ``battery_charge`` (W) — power flowing INTO the battery
      - ``battery_discharge`` (W) — power flowing OUT of the battery

    Site load (consumption) is derived from the power balance:
      ``load = pv + battery_discharge − battery_charge``
    Plotted as a negative number on the right axis so the chart reads
    like a balance sheet (sources above zero, sinks below).
    """

    needs_power_history = True
    live_subject_kind = 'power'

    title = 'Battery  [%]'
    title_right = 'Solar / Load  [W]'

    # Time-domain smoothing (minutes). Power telemetry ticks at ~5 s; we
    # bin to 60 s and smooth in time so the curve shape doesn't depend
    # on sample density.
    SIGMA_KW_MIN = 3.0
    SIGMA_SOC_MIN = 3.0
    # Per-series envelope toggles. SoC envelope is mostly flat (slow,
    # quasi-monotone), so it just clutters the area fill — off by default.
    SHOW_ENVELOPE_PV = True
    SHOW_ENVELOPE_LOAD = True
    SHOW_ENVELOPE_SOC = False

    # ``pv_power`` / battery flow sanity bounds; anything outside is treated
    # as a sentinel/garbage reading and dropped.
    _POWER_W_MIN = -1_000_000.0
    _POWER_W_MAX = 1_000_000.0
    _SENTINEL_INT32_MIN = -2_147_483_648

    def __init__(self, *, soc_warn_pct: float = 30.0,
                 soc_danger_pct: float = 15.0) -> None:
        super().__init__()
        self.soc_warn_pct = float(soc_warn_pct)
        self.soc_danger_pct = float(soc_danger_pct)
        self.ax_p = None
        # Time-binned storage — three metrics × today/yesterday.
        self._soc_today = ck.TimeBinSeries()
        self._soc_yest = ck.TimeBinSeries()
        self._pv_today = ck.TimeBinSeries()
        self._pv_yest = ck.TimeBinSeries()
        self._load_today = ck.TimeBinSeries()
        self._load_yest = ck.TimeBinSeries()
        self._line_soc_today = None
        self._line_soc_yest = None
        self._fill_soc_today = None      # area-from-zero (SoC visual)
        self._fill_soc_envelope = None   # min/max envelope (off by default)
        self._line_pv_today = None
        self._line_pv_yest = None
        self._fill_pv_envelope = None
        self._line_load_today = None
        self._line_load_yest = None
        self._fill_load_envelope = None
        self._overlay_soc = None
        self._overlay_kw = None
        # value tile only (2026-11-18, as the Utilities POWER box): battery icon, ▲ / ▼ charging, ☀ solar, ⚡ load
        self._overlay_soc_icon = None
        self._overlay_charge = None
        self._overlay_pv = None
        self._overlay_load = None

    def init_axes(self, ax) -> None:
        super().init_axes(ax)
        ax.set_ylim(0, 100)
        ax.set_yticks([0, 25, 50, 75])     # no 100: on the top edge it ran into the lowest label of the chart above
        ax.axhspan(0, self.soc_danger_pct, color=ck.COLOR_DANGER,
                   alpha=0.20, linewidth=0, zorder=0)
        ax.axhspan(self.soc_danger_pct, self.soc_warn_pct,
                   color=ck.COLOR_WARN, alpha=0.15, linewidth=0, zorder=0)
        self._line_soc_yest, = ax.plot([], [], '-', color=ck.COLOR_BATTERY,
                                       alpha=ck.YESTERDAY_ALPHA, linewidth=0.9,
                                       zorder=2)
        self._line_soc_today, = ax.plot([], [], '-', color=ck.COLOR_BATTERY,
                                        linewidth=1.3, zorder=4)

        # Twin axis: solar + load. Solar is plotted positive, load is
        # plotted as a negative number (so source/sink reads visually).
        self.ax_p = ax.twinx()
        self.ax_p.set_facecolor('none')
        self.ax_p.grid(False)
        self.ax_p.tick_params(axis='y', direction='in', length=4, pad=-4,
                              labelsize=9, colors=ck.COLOR_SOLAR)
        for label in self.ax_p.get_yticklabels():
            label.set_horizontalalignment('right')
        for side in ('top', 'bottom', 'left'):
            self.ax_p.spines[side].set_visible(False)
        self.ax_p.spines['right'].set_color(ck.COLOR_SOLAR)
        # Both PV and Load are plotted positive — y_min anchored at 0
        # so autoscale doesn't shift the baseline as data flows in.
        self.ax_p.set_ylim(bottom=0)
        self._line_pv_yest, = self.ax_p.plot([], [], '-', color=ck.COLOR_SOLAR,
                                             alpha=ck.YESTERDAY_ALPHA,
                                             linewidth=0.9, zorder=2)
        self._line_pv_today, = self.ax_p.plot([], [], '-', color=ck.COLOR_SOLAR,
                                              linewidth=1.3, zorder=4)
        self._line_load_yest, = self.ax_p.plot([], [], '-', color=ck.COLOR_LOAD,
                                               alpha=ck.YESTERDAY_ALPHA,
                                               linewidth=0.9, zorder=2)
        self._line_load_today, = self.ax_p.plot([], [], '-', color=ck.COLOR_LOAD,
                                                linewidth=1.3, zorder=4)
        # Right-hand title pill on parent axes (see _HumidityPressurePanel).
        if self.tile_ax is None:    # else in the value tile (tile_title)
            ck.inline_title(ax, self.title_right, side='right', color=ck.COLOR_SOLAR)
        if self.tile_ax is None:
            self._overlay_soc = self._value_overlay(ax, x=0.99, y=0.72, color=ck.COLOR_BATTERY)
            self._overlay_kw = self._value_overlay(ax, x=0.99, y=0.32, color=ck.COLOR_SOLAR)
            return
        tile = self.tile_ax
        self._overlay_soc_icon, self._overlay_soc = ck.tile_icon_text(
            tile, 'battery', y=0.6, fontsize=ck.VALUE_TILE_FONTSIZE, color=ck.COLOR_BATTERY)
        self._overlay_charge = tile.text(0.97, 0.6, '', transform=tile.transAxes, ha='right', va='center',
                                         fontsize=12, fontweight='bold', zorder=12)
        self._overlay_pv = tile.text(ck.TILE_PAD_X, 0.36, '', transform=tile.transAxes, ha='left', va='center',
                                     fontsize=14, fontweight='bold', color=ck.COLOR_SOLAR, zorder=12)
        self._overlay_load = tile.text(ck.TILE_PAD_X, 0.17, '', transform=tile.transAxes, ha='left', va='center',
                                       fontsize=14, fontweight='bold', color=ck.COLOR_LOAD, zorder=12)

    # ---- helpers ----

    @classmethod
    def _valid_w(cls, v) -> Optional[float]:
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        if f == cls._SENTINEL_INT32_MIN or not (cls._POWER_W_MIN < f < cls._POWER_W_MAX):
            return None
        return f

    def _compute_balance(self, msm: dict):
        """Return ``(pv_w, load_w)`` (either may be None if missing)."""
        pv = self._valid_w(msm.get('pv_power'))
        bc = self._valid_w(msm.get('battery_charge'))
        bd = self._valid_w(msm.get('battery_discharge'))
        if bc is not None and bd is not None:
            load = (pv if pv is not None else 0.0) + bd - bc
        else:
            load = None
        return pv, load

    @staticmethod
    def _fmt_kw(w: Optional[float]) -> str:
        if w is None:
            return '—'
        kw = w / 1000.0
        return f"{kw:.1f}"

    # ---- alerts ----

    def alert_color(self, msm):
        try:
            soc = float(msm['state_of_charge'])
        except (KeyError, TypeError, ValueError):
            return None
        if soc <= self.soc_danger_pct:
            return ck.COLOR_DANGER
        if soc <= self.soc_warn_pct:
            return ck.COLOR_WARN
        return None

    # ---- redraws ----

    @staticmethod
    def _remove(artist):
        if artist is not None:
            try:
                artist.remove()
            except (ValueError, AttributeError):
                pass

    def _smoothed(self, bins: 'ck.TimeBinSeries', sigma_min: float):
        """Return ``(xs, mean, mn, mx)`` smoothed in time."""
        xs = bins.centres
        mean = ck.time_smooth_bins(bins.mean, sigma_minutes=sigma_min,
                                   bin_width_s=bins.bin_width_s)
        mn = ck.time_smooth_bins(bins.mn, sigma_minutes=sigma_min,
                                 bin_width_s=bins.bin_width_s)
        mx = ck.time_smooth_bins(bins.mx, sigma_minutes=sigma_min,
                                 bin_width_s=bins.bin_width_s)
        return xs, mean, mn, mx

    def render(self) -> None:
        if not self._dirty or self.ax is None:
            return
        # ---- SoC (left axis) ----
        if self._soc_today.has_data():
            xs, mean, mn, mx = self._smoothed(self._soc_today, self.SIGMA_SOC_MIN)
            if self._line_soc_today is not None:
                self._line_soc_today.set_data(xs, mean)
            self._remove(self._fill_soc_today)
            self._fill_soc_today = self.ax.fill_between(
                xs, 0, mean, color=ck.COLOR_BATTERY, alpha=0.18,
                linewidth=0, zorder=3)
            self._remove(self._fill_soc_envelope)
            self._fill_soc_envelope = None
            if self.SHOW_ENVELOPE_SOC:
                self._fill_soc_envelope = self.ax.fill_between(
                    xs, mn, mx, color=ck.COLOR_BATTERY, alpha=0.10,
                    linewidth=0, zorder=2)
        if self._soc_yest.has_data() and self._line_soc_yest is not None:
            xs, mean, _, _ = self._smoothed(self._soc_yest, self.SIGMA_SOC_MIN)
            self._line_soc_yest.set_data(xs, mean)
        # ---- PV / Load (right twin axis) ----
        self._render_kw_today(self._pv_today, self._line_pv_today,
                              ck.COLOR_SOLAR, self.SHOW_ENVELOPE_PV,
                              '_fill_pv_envelope')
        self._render_kw_today(self._load_today, self._line_load_today,
                              ck.COLOR_LOAD, self.SHOW_ENVELOPE_LOAD,
                              '_fill_load_envelope')
        if self._pv_yest.has_data() and self._line_pv_yest is not None:
            xs, mean, _, _ = self._smoothed(self._pv_yest, self.SIGMA_KW_MIN)
            self._line_pv_yest.set_data(xs, mean)
        if self._load_yest.has_data() and self._line_load_yest is not None:
            xs, mean, _, _ = self._smoothed(self._load_yest, self.SIGMA_KW_MIN)
            self._line_load_yest.set_data(xs, mean)
        # Manual right-axis y-bound: set_ylim(bottom=0) in init_axes
        # pinned the bottom but the autoscaler is disabled, so we
        # compute the top from the smoothed values (ignoring NaN) of
        # all four PV/Load series.
        if self.ax_p is not None:
            top = 0.0
            for bins, sigma in ((self._pv_today, self.SIGMA_KW_MIN),
                                (self._pv_yest, self.SIGMA_KW_MIN),
                                (self._load_today, self.SIGMA_KW_MIN),
                                (self._load_yest, self.SIGMA_KW_MIN)):
                if bins.has_data():
                    smoothed = ck.time_smooth_bins(
                        bins.mx, sigma_minutes=sigma,
                        bin_width_s=bins.bin_width_s)
                    finite = smoothed[np.isfinite(smoothed)]
                    if finite.size:
                        top = max(top, float(finite.max()))
            if top <= 0:
                top = 100.0
            self.ax_p.set_ylim(0, top * 1.10)
        self._dirty = False

    def _render_kw_today(self, bins, line, color, show_envelope, attr):
        if not bins.has_data() or line is None or self.ax_p is None:
            return
        xs, mean, mn, mx = self._smoothed(bins, self.SIGMA_KW_MIN)
        line.set_data(xs, mean)
        self._remove(getattr(self, attr))
        setattr(self, attr, None)
        if show_envelope:
            setattr(self, attr,
                    self.ax_p.fill_between(xs, mn, mx, color=color,
                                           alpha=0.12, linewidth=0,
                                           zorder=2))

    # ---- data hooks ----

    def on_power(self, hour, ts, msm, *, is_yesterday) -> None:
        try:
            soc = float(msm['state_of_charge'])
        except (KeyError, TypeError, ValueError):
            soc = None
        pv, load = self._compute_balance(msm)

        if soc is not None and 0.0 <= soc <= 100.0:
            (self._soc_yest if is_yesterday else self._soc_today).append(hour, soc)
            self._dirty = True
        if pv is not None:
            (self._pv_yest if is_yesterday else self._pv_today).append(hour, pv)
            self._dirty = True
        if load is not None:
            # Plot load POSITIVE on the same axis as PV — overlay text
            # still negates load for source/sink reading.
            (self._load_yest if is_yesterday else self._load_today).append(hour, load)
            self._dirty = True

    def on_live_summary(self, msm) -> None:
        try:
            soc = float(msm['state_of_charge'])
        except (KeyError, TypeError, ValueError):
            soc = None
        pv, load = self._compute_balance(msm)
        if self._overlay_soc is not None and soc is not None:
            self._overlay_soc.set_text(f"{soc:.0f} %")
            self._overlay_soc.set_color(self.alert_color(msm) or ck.COLOR_BATTERY)
            if self._overlay_soc_icon is not None:
                self._overlay_soc_icon.set_color(self.alert_color(msm) or ck.COLOR_BATTERY)
        if self._overlay_charge is not None:
            charge = (self._valid_w(msm.get('battery_charge')) or 0.0) - (self._valid_w(msm.get('battery_discharge'))
                                                                           or 0.0)
            if abs(charge) < 50:    # idle, as in Utilities
                self._overlay_charge.set_text('')
            else:
                self._overlay_charge.set_text('▲' if charge > 0 else '▼')
                self._overlay_charge.set_color(ck.COLOR_OK if charge > 0 else ck.COLOR_WARN)
        if self._overlay_pv is not None:
            self._overlay_pv.set_text(f"☀ {self._fmt_kw(pv)} kW" if pv else "☀ —")
            self._overlay_load.set_text(f"⚡ {self._fmt_kw(load)} kW")
        if self._overlay_kw is not None:
            # Format: "Solar / -Load kW" — load shown negative for the
            # source/sink convention.
            load_neg = (-load) if load is not None else None
            self._overlay_kw.set_text(
                f"{self._fmt_kw(pv)} / {self._fmt_kw(load_neg)} kW")

    def on_midnight_rollover(self) -> None:
        self._soc_today, self._soc_yest = ck.TimeBinSeries(), self._soc_today
        self._pv_today, self._pv_yest = ck.TimeBinSeries(), self._pv_today
        self._load_today, self._load_yest = ck.TimeBinSeries(), self._load_today
        self._dirty = True


class _WaterPanel(_Panel):
    """Water tank level [m3] (monitor2, 2026-11-12), today over yesterday like the Battery chart.

    Stream: ``telemetry.water.level``, field ``measurements.m3``. The meter writes ``ts`` in Chile local time, so the
    widget dates these messages by their NATS time (``_dual_day_history_loop(ts_from_nats=True)``). Bands: warning /
    danger below ``warn_pct`` / ``danger_pct`` of ``capacity_m3`` (as the Site panel). Little smoothing - a refill is
    a step and should stay one.
    Y axis (2026-11-12): not from zero but a ``span_m3`` (1 m3 = 1000 L) window around the data, so the daily use
    (~150-350 L) is visible; wider when the data do not fit (a refill), in 0.1 m3 steps.
    """

    needs_water_history = True
    title = 'Water  [m³]'
    COLOR_WATER = '#4fa8ff'
    SIGMA_MIN = 2.0
    span_m3 = 1.0

    def __init__(self, *, capacity_m3: float = 15.0, warn_pct: float = 20.0, danger_pct: float = 10.0) -> None:
        super().__init__()
        self.capacity_m3 = float(capacity_m3)
        self.warn_m3 = self.capacity_m3 * float(warn_pct) / 100.0
        self.danger_m3 = self.capacity_m3 * float(danger_pct) / 100.0
        self._today = ck.TimeBinSeries()
        self._yest = ck.TimeBinSeries()
        self._line_today = None
        self._line_yest = None
        self._fill_today = None
        self._overlay_drop = None       # value tile only (2026-11-18, as the Utilities WATER box): drop, m3, %
        self._overlay_m3 = None
        self._overlay_pct = None

    def init_axes(self, ax) -> None:
        super().init_axes(ax)
        if self.tile_ax is not None:
            self._overlay_drop, self._overlay_m3 = ck.tile_icon_text(
                self.tile_ax, 'drop', y=0.55, fontsize=ck.VALUE_TILE_FONTSIZE, color=self.COLOR_WATER)
            self._overlay_pct = self.tile_ax.text(ck.TILE_PAD_X, 0.3, '', transform=self.tile_ax.transAxes,
                                                  ha='left', va='center', fontsize=15, fontweight='bold', zorder=12)
        ax.set_ylim(0, self.capacity_m3)        # until the first data (then _rescale)
        ax.yaxis.set_major_locator(MaxNLocator(nbins=5, steps=[1, 2, 5]))
        ax.yaxis.set_major_formatter(FormatStrFormatter('%.1f'))
        ax.axhspan(0, self.danger_m3, color=ck.COLOR_DANGER, alpha=0.20, linewidth=0, zorder=0)
        ax.axhspan(self.danger_m3, self.warn_m3, color=ck.COLOR_WARN, alpha=0.15, linewidth=0, zorder=0)
        self._line_yest, = ax.plot([], [], '-', color=self.COLOR_WATER, alpha=ck.YESTERDAY_ALPHA,
                                   linewidth=0.9, zorder=2)
        self._line_today, = ax.plot([], [], '-', color=self.COLOR_WATER, linewidth=1.3, zorder=4)

    def _smoothed(self, bins):
        return bins.centres, ck.time_smooth_bins(bins.mean, sigma_minutes=self.SIGMA_MIN,
                                                 bin_width_s=bins.bin_width_s)

    def render(self) -> None:
        if not self._dirty or self.ax is None:
            return
        if self._today.has_data():
            xs, mean = self._smoothed(self._today)
            self._line_today.set_data(xs, mean)
            if self._fill_today is not None:
                try:
                    self._fill_today.remove()
                except (ValueError, AttributeError):
                    pass
            self._fill_today = self.ax.fill_between(xs, 0, mean, color=self.COLOR_WATER, alpha=0.18,
                                                    linewidth=0, zorder=3)
        if self._yest.has_data():
            xs, mean = self._smoothed(self._yest)
            self._line_yest.set_data(xs, mean)
        self._rescale()
        self._dirty = False

    def _rescale(self) -> None:
        values = [v for bins in (self._today, self._yest) if bins.has_data()
                  for v in np.asarray(bins.mean, dtype=float) if np.isfinite(v)]
        if not values:
            return
        lo, hi = min(values), max(values)
        if hi - lo <= self.span_m3:     # a fixed span_m3 window, centred on the data, on 0.1 m3
            bottom = _math.floor((lo + hi - self.span_m3) / 2 * 10) / 10
            top = bottom + self.span_m3
            if top < hi:
                bottom, top = bottom + 0.1, top + 0.1
        else:                           # does not fit (refill): the whole range
            bottom, top = _math.floor(lo * 10) / 10, _math.ceil(hi * 10) / 10
        self.ax.set_ylim(max(0.0, bottom), top)

    def on_water(self, hour, ts, msm, *, is_yesterday) -> None:
        minute = (is_yesterday, int(hour * 60))     # 1 Hz meter: one sample per minute is plenty (1-min bins)
        if minute == getattr(self, '_last_minute', None):
            return
        self._last_minute = minute
        try:
            m3 = float(msm['m3'])
        except (KeyError, TypeError, ValueError):
            return
        if 0.0 <= m3 <= self.capacity_m3 * 1.5:
            (self._yest if is_yesterday else self._today).append(hour, m3)
            self._dirty = True
            self._show_level(m3, old=is_yesterday)

    def _show_level(self, m3: float, *, old: bool = False) -> None:
        """The latest level in the value tile; the % coloured by the warn / danger bands, grey otherwise. The history
        replays in order, so the last call is the newest; ``old`` (yesterday - the 24 h replay of the 1 Hz meter
        takes minutes after a start): the value grey until today's arrive."""
        if self._overlay_m3 is None:
            return
        self._overlay_m3.set_text(f"{m3:.1f} m³")
        self._overlay_m3.set_color(ck.FG_DIM if old else self.COLOR_WATER)
        self._overlay_drop.set_color(ck.FG_DIM if old else self.COLOR_WATER)
        pct = 100.0 * m3 / self.capacity_m3
        self._overlay_pct.set_text(f"{pct:.0f} %")
        self._overlay_pct.set_color(ck.COLOR_DANGER if m3 <= self.danger_m3 else ck.COLOR_WARN if m3 <= self.warn_m3
                                    else ck.FG_DIM)

    def on_midnight_rollover(self) -> None:
        self._today, self._yest = ck.TimeBinSeries(), self._today
        self._dirty = True


class _DomeWindAzPanel(_Panel):
    """Per-telescope dome-vs-wind alignment angle, telescope-coloured.

    Plots the smallest angular distance (0..180°) between the dome
    azimuth (currently sourced from ``mount.azimuth`` as a proxy — OCM
    has no separate dome.azimuth subject) and the wind direction. A
    danger band along the bottom marks alignments below
    ``danger_zone_deg`` (wind blowing close to the open dome face).
    """

    needs_weather_history = True
    needs_dome_state = True
    needs_mount_az = True

    def __init__(self, main_window, telescopes: Sequence[str],
                 danger_zone_deg: float = 30.0) -> None:
        super().__init__()
        self.main_window = main_window
        self.telescopes = list(telescopes)
        self.danger_zone_deg = float(danger_zone_deg)
        self.title = f'Dome ↔ Wind alignment  [°  – danger <{int(self.danger_zone_deg)}°]'
        self._latest_az: Dict[str, Optional[float]] = {t: None for t in self.telescopes}
        self._latest_open: Dict[str, Optional[bool]] = {t: None for t in self.telescopes}
        self._latest_wind_dir: Optional[float] = None
        self._lines_open: Dict[str, Any] = {}
        self._lines_closed: Dict[str, Any] = {}
        self._series: Dict[str, Tuple[List[float], List[float], List[bool]]] = {
            t: ([], [], []) for t in self.telescopes  # (hours, divergences, was_open)
        }

    def init_axes(self, ax) -> None:
        super().init_axes(ax)
        ax.set_ylim(0, 180)
        ax.set_yticks([0, 30, 60, 90, 120, 150, 180])
        ax.axhspan(0, self.danger_zone_deg, color=ck.COLOR_DOME_DANGER,
                   alpha=0.18, linewidth=0, zorder=0)
        for tel in self.telescopes:
            color = ck.telescope_color(self.main_window, tel)
            self._lines_open[tel], = ax.plot([], [], '-', color=color,
                                             linewidth=1.6, zorder=4,
                                             label=f'{tel} (open)')
            self._lines_closed[tel], = ax.plot([], [], ':', color=color,
                                               linewidth=1.4, alpha=0.7,
                                               zorder=3, label=f'{tel} (closed)')

    def restamp_telescope_colors(self) -> None:
        for tel in self.telescopes:
            color = ck.telescope_color(self.main_window, tel)
            if tel in self._lines_open:
                self._lines_open[tel].set_color(color)
            if tel in self._lines_closed:
                self._lines_closed[tel].set_color(color)

    def _maybe_append(self, tel: str, hour: float) -> None:
        az = self._latest_az.get(tel)
        wd = self._latest_wind_dir
        if az is None or wd is None:
            return
        diff = ck.circular_diff_deg(az, wd)
        is_open = bool(self._latest_open.get(tel))
        hours, diffs, opens = self._series[tel]
        if hours and abs(hours[-1] - hour) < 1e-4:
            hours[-1] = hour; diffs[-1] = diff; opens[-1] = is_open
        else:
            hours.append(hour); diffs.append(diff); opens.append(is_open)
            if len(hours) > 5000:
                del hours[:1000]; del diffs[:1000]; del opens[:1000]
        self._refresh_lines(tel)

    def _refresh_lines(self, tel: str) -> None:
        hours, diffs, opens = self._series[tel]
        # Split into segments by shutter state; mask out the off-state with NaN
        # so set_data on a single Line2D draws only the matching state.
        x_open: List[float] = []
        y_open: List[float] = []
        x_closed: List[float] = []
        y_closed: List[float] = []
        for h, d, is_open in zip(hours, diffs, opens):
            if is_open:
                x_open.append(h); y_open.append(d)
                x_closed.append(h); y_closed.append(np.nan)
            else:
                x_closed.append(h); y_closed.append(d)
                x_open.append(h); y_open.append(np.nan)
        self._lines_open[tel].set_data(x_open, y_open)
        self._lines_closed[tel].set_data(x_closed, y_closed)

    def on_weather(self, hour, ts, msm, *, is_yesterday) -> None:
        if is_yesterday:
            return
        try:
            self._latest_wind_dir = float(msm['wind_dir_deg'])
        except (KeyError, TypeError, ValueError):
            return
        for tel in self.telescopes:
            self._maybe_append(tel, hour)

    def on_dome_state(self, tel, shutter_open) -> None:
        if tel not in self._latest_open:
            return
        self._latest_open[tel] = shutter_open
        self._maybe_append(tel, _hour_now_utc())

    def on_mount_az(self, tel, az_deg, hour) -> None:
        if tel not in self._latest_az:
            return
        self._latest_az[tel] = float(az_deg) % 360.0
        self._maybe_append(tel, hour)

    def on_midnight_rollover(self) -> None:
        for tel in self.telescopes:
            self._series[tel] = ([], [], [])
            self._refresh_lines(tel)


class _PerTelescopeScatterPanel(_Panel):
    """Common implementation for per-telescope time-series scatter panels.

    Subclasses populate ``self._series[tel]`` with (hour, value) pairs via
    one of the ``on_*`` hooks; this base handles axis setup, line creation
    and autoscaling.
    """

    y_min: Optional[float] = 0.0
    y_max: Optional[float] = None
    marker: str = 'o'
    line_style: str = '-'

    def __init__(self, main_window, telescopes: Sequence[str]) -> None:
        super().__init__()
        self.main_window = main_window
        self.telescopes = list(telescopes)
        self._series: Dict[str, Tuple[List[float], List[float]]] = {
            t: ([], []) for t in self.telescopes}
        self._lines: Dict[str, Any] = {}

    def init_axes(self, ax) -> None:
        super().init_axes(ax)
        if self.y_min is not None and self.y_max is not None:
            ax.set_ylim(self.y_min, self.y_max)
        for tel in self.telescopes:
            color = ck.telescope_color(self.main_window, tel)
            self._lines[tel], = ax.plot(
                [], [], f'{self.marker}{self.line_style}', color=color,
                markersize=2.6, linewidth=1.0, alpha=0.45,
                markeredgewidth=0, zorder=4, label=tel)

    def restamp_telescope_colors(self) -> None:
        for tel in self.telescopes:
            if tel in self._lines:
                self._lines[tel].set_color(ck.telescope_color(self.main_window, tel))

    def _append(self, tel: str, hour: float, value: float) -> None:
        if tel not in self._series:
            return
        hours, vals = self._series[tel]
        hours.append(hour); vals.append(value)
        if len(hours) > 4000:
            del hours[:1000]; del vals[:1000]
        self._lines[tel].set_data(hours, vals)
        if self.ax is not None and (self.y_min is None or self.y_max is None):
            self.ax.relim()
            self.ax.autoscale_view(scalex=False, scaley=True)

    def on_session_reset(self) -> None:
        for tel in self.telescopes:
            self._series[tel] = ([], [])
            if tel in self._lines:
                self._lines[tel].set_data([], [])


# Opacity of the green / yellow / red quality zones behind the FWHM and zero point charts.
ZONE_OK_ALPHA = 0.05
ZONE_WARN_ALPHA = 0.08
ZONE_DANGER_ALPHA = 0.10


def _off_scale_marks(ax, color: str, *, top: bool):
    """Triangles on the top / bottom edge of the chart for points beyond the scale; ``set_data(hours, [y] * n)``
    with y in axes fraction (``OFF_SCALE_TOP`` / ``OFF_SCALE_BOTTOM``), so they stay on the edge when it rescales."""
    line, = ax.plot([], [], '^' if top else 'v', color=color, markersize=6, alpha=0.95,
                    markeredgecolor='#ffffff', markeredgewidth=0.6, zorder=9,
                    transform=ax.get_xaxis_transform())
    return line


OFF_SCALE_TOP = 0.96
OFF_SCALE_BOTTOM = 0.04


class _FwhmPanel(_PerTelescopeScatterPanel):
    """FWHM in arc-seconds, sourced from ``tic.status.<tel>.fits.pipeline.faststat``.

    Mirrors halina's data extraction: ``raw.fwhm.fwhm_x``/``fwhm_y``
    averaged, multiplied by ``raw.header.SCALE`` (arcsec/px). Restricted
    to ``IMAGETYP == 'science'`` frames as halina does.

    Live overlay: the last value of each telescope with a frame this night,
    one under another, all shown the whole time, each in the telescope's
    colour, ordered by the camera pixel scale from the observatory config,
    the largest on top (telescopes without one at the bottom).
    A value that arrived more than ``OVERLAY_FRESH_WINDOW_SEC`` before the
    most recent sample on *any* telescope is dimmed, so a stalled telescope
    is not read as current seeing. This compares arrivals, not wall-clock:
    when all telescopes stop at the end of the night none of them dims.
    """

    needs_faststat = True
    title = 'FWHM  [arcsec]'
    y_min = 0.4   # sub-arcsec is exceptional; tighten the floor so 1–3" reads clearly
    y_max = 3.0   # default top; grows with the data of the night (see _rescale)
    Y_MAX_LIMIT = 6.0   # the scale never grows past this; frames above are marked on the top edge
    WARN_ABOVE = 2.0    # green zone below, yellow above
    DANGER_ABOVE = 2.5  # red zone above
    marker = 'o'
    line_style = ''  # markers only — frames arrive irregularly

    OVERLAY_Y_CENTER = 0.46            # middle of the stack of live values
    OVERLAY_ROWS = (0.26, 20)          # row step, font size - up to 3 values
    OVERLAY_ROWS_DENSE = (0.18, 14)    # the same for 4 and more
    OVERLAY_ALPHA = 0.85               # over the chart; opaque in the value tile
    OVERLAY_STALE_DIM = 0.4            # opacity factor of a stale value
    OVERLAY_FRESH_WINDOW_SEC = 30 * 60.0  # max arrival skew vs newest sample
    SMOOTH_SIGMA = {'default': 5.0, 'zb08': 8.0}
    MAX_SEGMENT_GAP_HOURS = 0.5
    MIN_SEGMENT_POINTS = 3

    def __init__(self, main_window, telescopes: Sequence[str]) -> None:
        super().__init__(main_window, telescopes)
        # Per-telescope: latest arcsec value and the monotonic clock at
        # arrival. Monotonic so the window is unaffected by day rollover
        # or system-clock adjustments.
        self._latest: Dict[str, Tuple[float, float]] = {}
        self._smooth_lines: Dict[str, Any] = {}
        self._off_scale: Dict[str, Any] = {}

    title_side = 'right'   # title pinned where there's daytime gap, no data

    def init_axes(self, ax) -> None:
        super().init_axes(ax)
        ax.axhspan(0.0, self.WARN_ABOVE,
                   color=ck.COLOR_OK, alpha=ZONE_OK_ALPHA, linewidth=0, zorder=0)
        ax.axhspan(self.WARN_ABOVE, self.DANGER_ABOVE,
                   color=ck.COLOR_WARN, alpha=ZONE_WARN_ALPHA, linewidth=0, zorder=0)
        ax.axhspan(self.DANGER_ABOVE, 100.0,
                   color=ck.COLOR_DANGER, alpha=ZONE_DANGER_ALPHA, linewidth=0, zorder=0)
        for tel in self.telescopes:
            color = ck.telescope_color(self.main_window, tel)
            if tel in self._lines:
                self._lines[tel].set_markersize(2.7)
                self._lines[tel].set_alpha(0.37)
            self._smooth_lines[tel], = ax.plot(
                [], [], '-', color=color, linewidth=1.4, alpha=0.95,
                zorder=7)
            self._off_scale[tel] = _off_scale_marks(ax, color, top=True)
        self._rescale()
        for tel in self.telescopes:     # one attribute each, so that ``_hide_overlays`` finds them
            setattr(self, f'_overlay_{tel}', self._value_overlay(ax, alpha=self.OVERLAY_ALPHA))

    def restamp_telescope_colors(self) -> None:
        super().restamp_telescope_colors()
        for tel, line in self._smooth_lines.items():
            line.set_color(ck.telescope_color(self.main_window, tel))
        for tel, line in self._off_scale.items():
            line.set_color(ck.telescope_color(self.main_window, tel))
            line.set_markeredgecolor('#ffffff')     # set_color changes the edge too
        # Re-apply the blended colour and the order of the overlay in case
        # nats_cfg arrived after init.
        self._refresh_overlay()

    def on_faststat(self, tel, hour, raw) -> None:
        try:
            if raw['header'].get('IMAGETYP') != 'science':
                return
            fwhm = 0.5 * (float(raw['fwhm']['fwhm_x']) + float(raw['fwhm']['fwhm_y']))
            scale = float(raw['header']['SCALE'])
        except (KeyError, TypeError, ValueError):
            return
        if fwhm <= 0 or fwhm > 30 or scale <= 0:
            return
        arcsec = fwhm * scale
        self._append(tel, hour, arcsec)
        self._latest[tel] = (arcsec, time.monotonic())
        self._refresh_smoothed(tel)
        self._rescale()
        self._refresh_overlay()

    def _rescale(self) -> None:
        """Top of the scale: ``y_max``, higher when a frame of this night is above it, up to ``Y_MAX_LIMIT``.
        Frames above the limit get a triangle on the top edge."""
        if self.ax is None:
            return
        highest = max((max(vals) for _h, vals in self._series.values() if vals), default=0.0)
        top = self.y_max
        if highest > top:
            top = min(highest * 1.05, self.Y_MAX_LIMIT)
        self.ax.set_ylim(self.y_min, top)
        step = 0.5 if top <= 3.5 else 1.0
        self.ax.set_yticks(np.arange(step, top - 1e-9, step))
        for tel, line in self._off_scale.items():
            hours = [h for h, v in zip(*self._series[tel]) if v > self.Y_MAX_LIMIT]
            line.set_data(hours, [OFF_SCALE_TOP] * len(hours))

    def _refresh_smoothed(self, tel: str) -> None:
        line = self._smooth_lines.get(tel)
        if line is None:
            return
        hours, vals = self._series.get(tel, ([], []))
        if not hours:
            line.set_data([], [])
            return

        idx = np.argsort(np.asarray(hours, dtype=float))
        x_sorted = np.asarray(hours, dtype=float)[idx]
        y_sorted = np.asarray(vals, dtype=float)[idx]

        if x_sorted.size > 1:
            cuts = np.where(np.diff(x_sorted) > self.MAX_SEGMENT_GAP_HOURS)[0] + 1
            seg_x = np.split(x_sorted, cuts)
            seg_y = np.split(y_sorted, cuts)
        else:
            seg_x = [x_sorted]
            seg_y = [y_sorted]

        out_x: List[float] = []
        out_y: List[float] = []
        if tel in self.SMOOTH_SIGMA.keys():
            smooth_sigma = self.SMOOTH_SIGMA[tel]
        else:
            smooth_sigma = self.SMOOTH_SIGMA['default']
        for sx, sy in zip(seg_x, seg_y):
            if sx.size < self.MIN_SEGMENT_POINTS:
                continue
            sy_smooth = ck.gaussian_filter1d(sy, sigma=smooth_sigma)
            if out_x:
                out_x.append(np.nan)
                out_y.append(np.nan)
            out_x.extend(sx.tolist())
            out_y.extend(sy_smooth.tolist())
        line.set_data(out_x, out_y)

    def _overlay_order(self) -> List[str]:
        """Telescopes with a value, from the largest camera pixel scale to the smallest; without one - last."""
        cfg = getattr(self.main_window, 'nats_cfg', None)
        return sorted((t for t in self.telescopes if t in self._latest),
                      key=lambda t: -(ck.telescope_pixel_scale(cfg, t) or 0.0))

    def _refresh_overlay(self) -> None:
        if self.ax is None:
            return
        for tel in self.telescopes:
            if tel not in self._latest:
                getattr(self, f'_overlay_{tel}').set_text('')
        newest = max((ts for _, ts in self._latest.values()), default=0.0)
        order = self._overlay_order()
        step, fontsize = self.OVERLAY_ROWS if len(order) <= 3 else self.OVERLAY_ROWS_DENSE
        for row, tel in enumerate(order):
            overlay = getattr(self, f'_overlay_{tel}')
            y = self.OVERLAY_Y_CENTER + step * ((len(order) - 1) / 2 - row)
            overlay.set_y(y if self.tile_ax is None else 0.06 + 0.78 * y)   # tile: as in ``_value_overlay``
            overlay.set_fontsize(fontsize)
            value, ts = self._latest[tel]
            overlay.set_text(f'{value:.2f} "')
            # 30% blend toward neutral grey so the colour reads identifiably
            # but doesn't clash with the dark theme on saturated values.
            overlay.set_color(ck.blend_colors(ck.telescope_color(self.main_window, tel), ck.FG_TEXT, 0.30))
            alpha = self.OVERLAY_ALPHA if self.tile_ax is None else 1.0
            stale = newest - ts > self.OVERLAY_FRESH_WINDOW_SEC
            overlay.set_alpha(alpha * self.OVERLAY_STALE_DIM if stale else alpha)

    def on_session_reset(self) -> None:
        super().on_session_reset()
        for line in self._smooth_lines.values():
            line.set_data([], [])
        self._rescale()
        self._latest.clear()
        self._refresh_overlay()


class _QualityPanel(_PerTelescopeScatterPanel):
    """Star-presence quality ratio, sourced from ``pipeline.zdf``.

    Field path mirrors halina master:
    ``zdf.stars_presence.stars_ok_ratio`` × 100 (fallback ``ratio_no_bkg["1"]`` for older messages).
    """

    needs_zdf = True
    title = 'Quality  [%]'
    y_min = 0.0
    y_max = 100.0
    marker = 'o'
    line_style = ''

    def on_zdf(self, tel, hour, content) -> None:
        try:
            sp = content['stars_presence']
            if sp.get('stars_ok_ratio') is not None:
                ratio = float(sp['stars_ok_ratio'])
            else:
                ratio = float(sp['ratio_no_bkg']['1'])
        except (LookupError, TypeError, ValueError, AttributeError):
            return
        self._append(tel, hour, ratio * 100.0)


class _PhotZeroPanel(_Panel):
    """Photometric zero point, sourced from ``tic.status.<tel>.zero_monitor.lc``.

    Each telescope's points are plotted as a translucent scatter (fill
    by telescope colour, edge by filter colour). On top of that, a
    bright white gaussian-smoothed (sigma=3) curve combining points
    from ALL telescopes is the headline signal of the panel: the
    "site-wide photometric quality" trend. Its most-recent value is
    shown as a big overlay, coloured by alert zone — green when the
    site is photometric, amber when degraded, red when poor. The
    overlay therefore tracks the *trend line's* tip, not any single
    telescope's last frame, so it conveys current site quality rather
    than the latest individual measurement.

    Alert bands (zone shading on the panel background and applied to
    the overlay text):
      * value ≥ ``GREEN_THRESHOLD`` (-0.05): photometric quality OK
      * ``YELLOW_THRESHOLD`` ≤ value < green: degraded
      * value < ``YELLOW_THRESHOLD`` (-0.10): poor / non-photometric
    """

    needs_zero_monitor = True
    title = 'Photometric Zero  [mag]'
    title_side = 'right'   # falls into the daytime gap, doesn't cover data

    GREEN_THRESHOLD = -0.1
    YELLOW_THRESHOLD = -0.2
    SMOOTH_SIGMA = 5.0
    Y_MAX = 0.05    # fixed scale top
    Y_MIN = -0.25  # default bottom; goes down with the data of the night (see _rescale)
    Y_MIN_LIMIT = -1.0  # the scale never goes below this; points below are marked on the bottom edge
    # Constant colour for the site-wide trend line. Pure white is unused
    # elsewhere in the chart palette, so it visually flags "average across
    # telescopes" without colliding with any telescope or filter colour.
    MEAN_LINE_COLOR = '#ffffff'
    # ±1σ confidence band around the trend line: local Gaussian-weighted
    # scatter (same sigma as the trend), drawn as a barely-visible white fill.
    BAND_ALPHA = 0.15
    # Maximum hour-of-day gap between consecutive samples that still counts
    # as "the same segment" of the trend curve. Anything wider gets a NaN
    # break so the line doesn't connect islands of points across hours of
    # silence (e.g. yesterday-late-night points spanning to current night).
    MAX_SEGMENT_GAP_HOURS = 0.5
    # Minimum samples in a segment before we apply Gaussian smoothing.
    # Singletons / pairs draw as raw markers via the per-tel scatter
    # already; the trend line just doesn't extend through them.
    MIN_SEGMENT_POINTS = 4

    def __init__(self, main_window, telescopes: Sequence[str]) -> None:
        super().__init__()
        self.main_window = main_window
        self.telescopes = list(telescopes)
        self._series: Dict[str, Tuple[List[float], List[float], List[str]]] = {
            t: ([], [], []) for t in self.telescopes
        }
        # Raw points keyed by (filter, oca_jd): zero_monitor re-publishes the
        # same frame several times (jk15: 2-3x, sometimes with a slightly
        # different value), so values of one moment are averaged into one
        # point instead of being plotted and smoothed N times.
        # value: [hour, sum_of_zp, count]
        self._points: Dict[str, Dict[Tuple[str, float], List[float]]] = {
            t: {} for t in self.telescopes
        }
        self._scatters: Dict[str, Any] = {}
        self._off_scale: Dict[str, Any] = {}
        self._line_smoothed = None
        self._band = None
        self._overlay_avg = None

    # Two oca_jd closer than this (days, ~0.1 s) are the same moment.
    SAME_MOMENT_OCA_JD = 1e-6
    MAX_POINTS_PER_TEL = 4000

    def init_axes(self, ax) -> None:
        super().init_axes(ax)
        # Drop the leading zero ("-.05") — the label is clipped at the edge anyway.
        ax.yaxis.set_major_formatter(
            lambda v, _pos: '0' if abs(v) < 1e-9 else f'{v:.2f}'.replace('0.', '.', 1))
        # Threshold zone bands — drawn behind data so colour shifts read
        # as background quality state.
        ax.axhspan(self.GREEN_THRESHOLD, 1.0,
                   color=ck.COLOR_OK, alpha=ZONE_OK_ALPHA, linewidth=0, zorder=0)
        ax.axhspan(self.YELLOW_THRESHOLD, self.GREEN_THRESHOLD,
                   color=ck.COLOR_WARN, alpha=ZONE_WARN_ALPHA, linewidth=0, zorder=0)
        ax.axhspan(-100.0, self.YELLOW_THRESHOLD,
                   color=ck.COLOR_DANGER, alpha=ZONE_DANGER_ALPHA, linewidth=0, zorder=0)
        # Reference line at ZP = 0 (nominal transparency). Thin, half-alpha
        # green: clearly separates from the faint green zone band behind it
        # without competing with the scatter or the white trend line.
        ax.axhline(0.0, color=ck.COLOR_OK, alpha=0.45,
                   linewidth=0.8, zorder=1)
        for tel in self.telescopes:
            color = ck.telescope_color(self.main_window, tel)
            self._scatters[tel] = ax.scatter([], [], s=7, c=color,
                                             alpha=0.37, edgecolors='none',
                                             linewidths=0, zorder=4, label=tel)
            self._off_scale[tel] = _off_scale_marks(ax, color, top=False)
        self._rescale()
        # Combined smoothed trend across all telescopes — the headline
        # signal of the panel ("site-wide photometric quality"). Bright
        # constant white at high alpha and elevated zorder so it reads
        # as the dominant line; kept thin (1.6 px) so per-telescope
        # scatter beneath stays legible. White is unused elsewhere in
        # the chart palette, marking this line as "not a telescope".
        self._line_smoothed, = ax.plot([], [], '-', color=self.MEAN_LINE_COLOR,
                                       linewidth=1.4, alpha=0.95, zorder=8)
        self._overlay_avg = self._value_overlay(ax)

    def restamp_telescope_colors(self) -> None:
        for tel in self.telescopes:
            if tel in self._scatters:
                self._scatters[tel].set_color(
                    ck.telescope_color(self.main_window, tel))
        for tel, line in self._off_scale.items():
            line.set_color(ck.telescope_color(self.main_window, tel))
            line.set_markeredgecolor('#ffffff')     # set_color changes the edge too

    def _rescale(self) -> None:
        """Bottom of the scale: ``Y_MIN``, lower when a point of this night is below it, down to ``Y_MIN_LIMIT``.
        Points below the limit get a triangle on the bottom edge."""
        if self.ax is None:
            return
        lowest = min((min(zps) for _h, zps, _f in self._series.values() if zps), default=0.0)
        bottom = self.Y_MIN
        if lowest < bottom:
            bottom = max(lowest * 1.05, self.Y_MIN_LIMIT)
        self.ax.set_ylim(bottom, self.Y_MAX)
        # Ticks from 0 downward (nothing above zero), sparser on a longer scale.
        step = 0.05 if bottom >= -0.3 else 0.1 if bottom >= -0.6 else 0.2
        self.ax.set_yticks(np.arange(0.0, bottom + 1e-9, -step))
        for tel, line in self._off_scale.items():
            hours, zps, _f = self._series[tel]
            low = [h for h, v in zip(hours, zps) if v < self.Y_MIN_LIMIT]
            line.set_data(low, [OFF_SCALE_BOTTOM] * len(low))

    def _color_for(self, value: float) -> str:
        if value >= self.GREEN_THRESHOLD:
            return ck.COLOR_OK
        if value >= self.YELLOW_THRESHOLD:
            return ck.COLOR_WARN
        return ck.COLOR_DANGER

    def on_zero_monitor(self, tel, hour, data) -> None:
        if tel not in self._series:
            return
        try:
            zp = float(data['zero_value'])
        except (KeyError, TypeError, ValueError):
            return
        if not _math.isfinite(zp):
            return
        flt = str(data.get('filter', '') or '')
        points = self._points[tel]
        try:
            moment = round(float(data['oca_jd']) / self.SAME_MOMENT_OCA_JD)
        except (KeyError, TypeError, ValueError):
            moment = round(hour * 3600.0 * 10.0)   # no oca_jd: 0.1 s buckets of the hour
        key = (flt, moment)
        acc = points.get(key)
        if acc is None:
            points[key] = [hour, zp, 1]
        else:
            acc[1] += zp
            acc[2] += 1
        if len(points) > self.MAX_POINTS_PER_TEL:
            for k in sorted(points, key=lambda k: points[k][0])[:1000]:
                del points[k]
        ordered = sorted(points.items(), key=lambda kv: kv[1][0])
        hours = [v[0] for _k, v in ordered]
        zps = [v[1] / v[2] for _k, v in ordered]
        fls = [k[0] for k, _v in ordered]
        self._series[tel] = (hours, zps, fls)
        edge = [ck.PHOT_FILTER_COLORS.get(f, '#888888') for f in fls]
        self._scatters[tel].set_offsets(np.column_stack((hours, zps)))
        self._scatters[tel].set_edgecolors(edge)
        self._rescale()
        self._refresh_smoothed_and_scale()

    def _refresh_smoothed_and_scale(self) -> None:
        self._set_band([], [], [])
        all_x: List[float] = []
        all_y: List[float] = []
        for _tel, (xs, ys, _) in self._series.items():
            all_x.extend(xs)
            all_y.extend(ys)
        if not all_x:
            if self._line_smoothed is not None:
                self._line_smoothed.set_data([], [])
            return
        idx = np.argsort(np.asarray(all_x))
        x_sorted = np.asarray(all_x, dtype=float)[idx]
        y_sorted = np.asarray(all_y, dtype=float)[idx]
        if datetime.datetime.now(datetime.timezone.utc).hour < 18.0:
            rem_after_18 = x_sorted < 18.0
            x_sorted = x_sorted[rem_after_18]
            y_sorted = y_sorted[rem_after_18]

        # Split into segments at gaps wider than MAX_SEGMENT_GAP_HOURS so
        # the trend never connects across hours of silence. Smooth each
        # segment independently with sigma=SMOOTH_SIGMA, then concatenate
        # with NaN separators (matplotlib breaks the line at NaN).
        if x_sorted.size > 1:
            cuts = np.where(np.diff(x_sorted) > self.MAX_SEGMENT_GAP_HOURS)[0] + 1
            seg_x = np.split(x_sorted, cuts)
            seg_y = np.split(y_sorted, cuts)
        else:
            seg_x = [x_sorted]
            seg_y = [y_sorted]

        out_x: List[float] = []
        out_y: List[float] = []
        out_sd: List[float] = []
        last_smoothed: Optional[float] = None
        for sx, sy in zip(seg_x, seg_y):
            if sx.size == 0:
                continue
            if sx.size >= self.MIN_SEGMENT_POINTS:
                sy_smooth = ck.gaussian_filter1d(sy, sigma=self.SMOOTH_SIGMA)
                sy2_smooth = ck.gaussian_filter1d(sy * sy, sigma=self.SMOOTH_SIGMA)
                sd = np.sqrt(np.clip(sy2_smooth - sy_smooth ** 2, 0.0, None))
                if out_x:
                    out_x.append(np.nan)
                    out_y.append(np.nan)
                    out_sd.append(np.nan)
                out_x.extend(sx.tolist())
                out_y.extend(sy_smooth.tolist())
                out_sd.extend(sd.tolist())
                last_smoothed = float(sy_smooth[-1])
            # Segments shorter than MIN_SEGMENT_POINTS are intentionally
            # not added to the trend line — the per-telescope scatter
            # already shows those raw points, and a smoothed line through
            # 1–3 samples is more misleading than helpful.

        if self._line_smoothed is not None:
            self._line_smoothed.set_data(out_x, out_y)
        self._set_band(out_x, out_y, out_sd)
        if self._overlay_avg is not None and last_smoothed is not None:
            self._overlay_avg.set_text(f"{last_smoothed:+.3f} mag")
            self._overlay_avg.set_color(self._color_for(last_smoothed))
        elif self._overlay_avg is not None:
            self._overlay_avg.set_text('')

    def _set_band(self, xs, ys, sds) -> None:
        """Redraw the ±1σ band; NaN separators split it into segments."""
        if self._band is not None:
            self._band.remove()
            self._band = None
        if self.ax is None or not xs:
            return
        x = np.asarray(xs, dtype=float)
        y = np.asarray(ys, dtype=float)
        sd = np.asarray(sds, dtype=float)
        self._band = self.ax.fill_between(
            x, y - sd, y + sd, color=self.MEAN_LINE_COLOR,
            alpha=self.BAND_ALPHA, linewidth=0, zorder=7)

    def on_session_reset(self) -> None:
        for tel in self.telescopes:
            self._series[tel] = ([], [], [])
            self._points[tel] = {}
            if tel in self._scatters:
                self._scatters[tel].set_offsets(np.zeros((0, 2)))
        self._rescale()
        if self._line_smoothed is not None:
            self._line_smoothed.set_data([], [])
        self._set_band([], [], [])
        if self._overlay_avg is not None:
            self._overlay_avg.set_text('')


class _CloudsPanel(_Panel):
    """Clouds from the allsky camera, ``data.overwatch.oca.allsky.clouds`` (one message per frame, ~2.4 min).

    A band along the top coloured by the sky state of each frame (thin yellow, veil yellow hatched, cloudy orange,
    overcast red, twilight light blue - clouds not measured then -, nothing when clear), and below it the share of the sky (above 30 deg) under the observers' marks: yellow (cirrus,
    semi-transparent or uncertain cloud, red included) and red (cloud that hides everything) as filled areas; a dashed
    white vertical line marks the current time. The big overlay is the state of the last frame. Gaps longer than
    MAX_SEGMENT_GAP_HOURS break the areas. The day (Sun above DAY_SUN_ALT, the horizon) is shaded grey, so in the
    daytime the moving time line runs over a grey "day" area instead of an empty chart; twilight is the blue band.
    """

    needs_clouds = True
    title = 'Clouds  [share of sky]'
    title_side = 'right'

    STATE_COLORS = {'thin': '#f6ce46', 'veil': '#f6ce46', 'cloudy': '#f28c28', 'overcast': '#ea4d3d',
                    'twilight': '#90caf9'}      # twilight: Sun above -18 deg, clouds not measured
    BAND_BOTTOM = 0.88          # the state band fills the top of the axes, data below
    MAX_SEGMENT_GAP_HOURS = 0.25
    FRAME_HOURS = 2.4 / 60      # width of one frame in the band
    DAY_SUN_ALT = 0.0           # deg; grey "day" from sunrise to sunset (twilight: the blue band of the frames)
    DAY_COLOR = '#808080'
    DAY_ALPHA = 0.18

    def __init__(self) -> None:
        super().__init__()
        self._rows: List[Tuple[float, str, float, float]] = []   # (hour, state, yellow, red)
        self._artists: List[Any] = []
        self._overlay_state = None
        self._now_line = None
        self._day_artists: List[Any] = []
        self._day_key = None        # UT date the day shading was computed for

    def _day_spans(self, day: datetime.date) -> List[Tuple[float, float]]:
        """Hours (0-24 UT axis) with the Sun above DAY_SUN_ALT: from the morning crossing of this UT day to the
        evening one; if that falls after midnight UT (deeper altitudes), the span wraps to the start of the axis"""
        midnight = datetime.datetime(day.year, day.month, day.day, tzinfo=datetime.timezone.utc)
        rise = next_sun_alt_event(midnight, self.DAY_SUN_ALT, 'rising')
        if rise is None:
            return []
        sets = next_sun_alt_event(rise, self.DAY_SUN_ALT, 'setting')
        if sets is None:
            return []
        start = (rise - midnight).total_seconds() / 3600.0
        end = start + (sets - rise).total_seconds() / 3600.0
        if end <= 24.0:
            return [(start, end)]
        return [(start, 24.0), (0.0, end - 24.0)]

    def _update_day_shading(self) -> None:
        today = datetime.datetime.now(datetime.timezone.utc).date()
        if self.ax is None or today == self._day_key:
            return
        self._day_key = today
        for a in self._day_artists:
            a.remove()
        self._day_artists = []
        try:
            spans = self._day_spans(today)
        except Exception as e:
            logger.warning(f'clouds panel: day shading failed: {e!r}')
            return
        for x0, x1 in spans:
            self._day_artists.append(self.ax.axvspan(x0, x1, color=self.DAY_COLOR, alpha=self.DAY_ALPHA,
                                                     linewidth=0, zorder=1))

    def init_axes(self, ax) -> None:
        super().init_axes(ax)
        ax.set_ylim(0.0, 1.0)
        ax.set_yticks([0.0, 0.5])
        ax.yaxis.set_major_formatter(lambda v, _pos: f'{v * 100:.0f}%')
        self._overlay_state = self._value_overlay(ax)
        self._now_line = ax.axvline(_hour_now_utc(), color='#ffffff', linestyle='--', linewidth=1.0, alpha=0.9, zorder=6)

    def on_clouds(self, hour: float, data: dict) -> None:
        marks = data.get('marks') or {}
        try:
            twilight = bool(data.get('twilight'))
            state = 'twilight' if twilight else 'veil' if data.get('veil') and data['state'] == 'thin' else str(data['state'])
            row = (hour, state, 0.0, 0.0) if twilight else (hour, state, float(marks.get('yellow') or 0.0), float(marks.get('red') or 0.0))
        except (KeyError, TypeError, ValueError):
            return
        self._rows.append(row)
        if len(self._rows) > 2000:
            del self._rows[:500]
        self._dirty = True

    def render(self) -> None:
        if self._now_line is not None:
            now = _hour_now_utc()
            self._now_line.set_xdata([now, now])
        self._update_day_shading()      # once per UT day
        if not self._dirty or self.ax is None:
            return
        self._dirty = False
        for a in self._artists:
            a.remove()
        self._artists = []
        if not self._rows:
            if self._overlay_state is not None:
                self._overlay_state.set_text('')
            return
        rows = sorted(self._rows)
        hours = np.array([r[0] for r in rows])
        yellow = np.array([r[2] for r in rows]) * self.BAND_BOTTOM
        red = np.array([r[3] for r in rows]) * self.BAND_BOTTOM
        cuts = np.where(np.abs(np.diff(hours)) > self.MAX_SEGMENT_GAP_HOURS)[0] + 1
        for idx in np.split(np.arange(len(rows)), cuts):
            x = hours[idx]
            self._artists.append(self.ax.fill_between(x, 0, yellow[idx], color='#f6ce46', alpha=0.45, linewidth=0, zorder=3))
            self._artists.append(self.ax.fill_between(x, 0, red[idx], color='#ea4d3d', alpha=0.75, linewidth=0, zorder=4))
        for state, color in self.STATE_COLORS.items():
            spans = [(h, self.FRAME_HOURS) for h, st, *_ in rows if st == state]
            if spans:
                # veil hatched, to tell it from thin of the same colour
                look = dict(facecolors='none', edgecolors=color, hatch='////') if state == 'veil' else dict(facecolors=color)
                self._artists.append(self.ax.broken_barh(spans, (self.BAND_BOTTOM + 0.02, 1.0 - self.BAND_BOTTOM - 0.02),
                                                         linewidth=0, zorder=5, **look))
        if self._overlay_state is not None:
            last = self._rows[-1][1]
            self._overlay_state.set_text(last)
            self._overlay_state.set_color(self.STATE_COLORS.get(last, ck.COLOR_OK))

    def on_session_reset(self) -> None:
        self._rows = []
        self._dirty = True


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------

def _hour_now_utc() -> float:
    n = datetime.datetime.now(datetime.timezone.utc)
    return n.hour + n.minute / 60.0 + n.second / 3600.0


def _today_midnight_utc() -> datetime.datetime:
    n = datetime.datetime.now(datetime.timezone.utc)
    return datetime.datetime(n.year, n.month, n.day, tzinfo=datetime.timezone.utc)


CLOUDS_SUBJECT = 'data.overwatch.oca.allsky.clouds'   # allsky_overwatch, one message per frame


# OCM is at -70°W → local noon = 16:00 UTC. Use that as the night boundary
# for pipeline-derived panels (FWHM, Quality, Phot Zero) so they only show
# the current observing night and reset cleanly at local noon each day.
_OCM_LOCAL_NOON_UTC_HOUR = 16


def _current_night_start_utc() -> datetime.datetime:
    """Start of the observing night currently shown, as a tz-aware UTC datetime.

    Must match the runtime reset, which wipes pipeline panels at sunset
    (``_do_sunset_reset``): until tonight's sunset the panels keep showing
    last night. So history replay starts at the most recent sunset —
    approximated as next sunset minus one day, minus a margin to absorb
    the day-to-day drift of sunset time. Falls back to the most recent
    local noon (16:00 UTC) if the ephemeris is unavailable.
    """
    now = datetime.datetime.now(datetime.timezone.utc)
    try:
        sunset = next_sun_alt_event(now, 0.0, 'setting')
    except Exception:
        sunset = None
    if sunset is not None:
        return sunset - datetime.timedelta(days=1, minutes=5)
    local_noon = now.replace(hour=_OCM_LOCAL_NOON_UTC_HOUR,
                             minute=0, second=0, microsecond=0)
    if local_noon > now:
        local_noon -= datetime.timedelta(days=1)
    return local_noon


def _next_sunset_utc() -> datetime.datetime:
    """Next OCM sunset event, as a UTC datetime."""
    now = datetime.datetime.now(datetime.timezone.utc)
    t = next_sun_alt_event(now, 0.0, 'setting')
    if t is None:
        # Degenerate geometry (never reached at OCM); push to "tomorrow"
        # as a safe fallback so any caller-side scheduler still ticks.
        return now + datetime.timedelta(days=1)
    return t


# ----------------------------------------------------------------------------
# Main page widget
# ----------------------------------------------------------------------------

class WeatherDataWidget(QWidget):

    DEFAULT_CHARTS: Tuple[str, ...] = ('wind', 'temperature', 'humidity_pressure', 'power')
    KNOWN_CHARTS = frozenset({
        'wind', 'humidity_pressure', 'humidity', 'pressure', 'temperature', 'power', 'water',
        'dome_wind_az', 'fwhm', 'quality', 'phot_zero', 'clouds',
    })

    def __init__(self, main_window, subject: str = 'telemetry.weather.davis',
                 power_subject: str = 'telemetry.power.data-manager',
                 water_subject: str = 'telemetry.water.level',
                 water_capacity_m3: float = 15.0,
                 water_warn_pct: float = 20.0,
                 water_danger_pct: float = 10.0,
                 vertical_screen: bool = False,
                 charts: Optional[Sequence[str]] = None,
                 dome_danger_zone_deg: float = 30.0,
                 humidity_warn_pct: float = 70.0,
                 humidity_danger_pct: float = 75.0,
                 temperature_danger_c: float = 0.0,
                 soc_warn_pct: float = 30.0,
                 soc_danger_pct: float = 15.0,
                 permanent_wind: bool = True,
                 show_time: bool = True,
                 show_values: bool = True,
                 value_tiles=False,
                 value_tile_width: float = 0.22,
                 **kwargs) -> None:
        super().__init__()
        self.main_window = main_window
        self.weather_subject = subject
        self.power_subject = power_subject
        self.water_subject = water_subject
        self.water_capacity_m3 = float(water_capacity_m3)
        self.water_warn_pct = float(water_warn_pct)
        self.water_danger_pct = float(water_danger_pct)
        self.vertical = bool(vertical_screen)
        self.dome_danger_zone_deg = float(dome_danger_zone_deg)
        self.humidity_warn_pct = float(humidity_warn_pct)
        self.humidity_danger_pct = float(humidity_danger_pct)
        self.temperature_danger_c = float(temperature_danger_c)
        self.soc_warn_pct = float(soc_warn_pct)
        self.soc_danger_pct = float(soc_danger_pct)
        self._draw_pending = False
        self._draw_interval_ms = 100
        # Start (UTC) of the night whose pipeline points (faststat, zdf,
        # zero_monitor, clouds) are accepted; set when the readers start,
        # moved forward on every sunset reset. See ``_point_hour``.
        self._night_start: Optional[datetime.datetime] = None
        self.permanent_wind = bool(permanent_wind)   # False: no wind chart unless asked (e.g. the Sky page)
        self.show_values = bool(show_values)    # False: no big live numbers over the charts (monitor2 Battery)
        self.show_time = bool(show_time)    # False: no LT / Sun / UT strip (monitor2 - the time is elsewhere, low panels)
        # chart names and live values in a column of tiles beside the charts, the charts clean (monitor2, 2026-11-18):
        # true / "left": left of the charts, "right": right of them; horizontal layout only
        self.value_tiles = value_tiles if value_tiles in ('left', 'right') else 'left' if value_tiles else None
        self.value_tile_width = float(value_tile_width)  # figure fraction; wider in narrow panels (ocarc strip)
        self.chart_keys = self._resolve_charts(charts)
        self.panels: List[_Panel] = self._build_panels()
        self._init_ui()
        QtCore.QTimer.singleShot(0, self.async_init)
        logger.info(f"WeatherDataWidget init done — charts={self.chart_keys}")

    # ---- chart selection ----------------------------------------------------

    def _resolve_charts(self, requested: Optional[Sequence[str]]) -> List[str]:
        if not requested:
            return list(self.DEFAULT_CHARTS)
        out: List[str] = []
        for key in requested:
            if key in self.KNOWN_CHARTS:
                if key not in out:
                    out.append(key)
            else:
                logger.warning(f"Unknown weather chart '{key}' — skipped.")
        if 'wind' not in out and self.permanent_wind:
            out.insert(0, 'wind')  # wind is permanent, unless the page says permanent_wind = false
        return out

    def _build_panels(self) -> List[_Panel]:
        telescopes = list(getattr(self.main_window, 'telescope_names', []))
        panels: List[_Panel] = []
        for key in self.chart_keys:
            if key == 'wind':
                panels.append(_WindPanel())
            elif key == 'humidity_pressure':
                panels.append(_HumidityPressurePanel(
                    warn_pct=self.humidity_warn_pct,
                    danger_pct=self.humidity_danger_pct))
            elif key == 'humidity':    # humidity_pressure split in two charts (monitor2, 2026-11-18)
                panels.append(_SimpleSeriesPanel(
                    measurement_key='humidity',
                    y_label='Humidity  [%]',
                    today_color=ck.COLOR_HUMIDITY,
                    y_min=0.0, y_max=100.0,
                    reject_above=100.5, reject_below=0.0,
                    zone_drawer=ck.humidity_zone_bands,
                    sigma_minutes=_HumidityPressurePanel.SIGMA_HUM_MIN,
                    overlay_unit='%', overlay_format='{:.0f}',
                    warn_above=self.humidity_warn_pct, danger_above=self.humidity_danger_pct,
                ))
            elif key == 'pressure':
                panels.append(_SimpleSeriesPanel(
                    measurement_key='pressure_Pa',
                    y_label='Pressure  [hPa]',
                    today_color=ck.COLOR_PRESSURE,
                    convert=_pressure_hpa,
                    reject_above=1100.0, reject_below=500.0,
                    sigma_minutes=_HumidityPressurePanel.SIGMA_PRES_MIN,
                    overlay_unit='hPa', overlay_format='{:.0f}',
                    y_min_initial=_HumidityPressurePanel.PRES_INITIAL_LO,
                    y_max_initial=_HumidityPressurePanel.PRES_INITIAL_HI,
                ))
            elif key == 'temperature':
                panels.append(_SimpleSeriesPanel(
                    measurement_key='temperature_C',
                    y_label='Temperature  [°C]',
                    today_color=ck.COLOR_TEMPERATURE,
                    reject_above=60.0, reject_below=-30.0,
                    sigma_minutes=5.0,  # temp swings faster than humid/pres
                    overlay_unit='°C',
                    danger_below=self.temperature_danger_c,
                    # OCM at 2800 m: deep-winter night ≈ -5 °C, summer day ≈ +25 °C.
                    # Sticky bounds so a freshly opened chart shows the full
                    # day-night swing instead of zooming into the first sample.
                    y_min_initial=-5.0, y_max_initial=25.0,
                ))
            elif key == 'power':
                panels.append(_PowerPanel(soc_warn_pct=self.soc_warn_pct,
                                          soc_danger_pct=self.soc_danger_pct))
            elif key == 'water':
                panels.append(_WaterPanel(capacity_m3=self.water_capacity_m3, warn_pct=self.water_warn_pct,
                                          danger_pct=self.water_danger_pct))
            elif key == 'dome_wind_az' and telescopes:
                panels.append(_DomeWindAzPanel(self.main_window, telescopes,
                                               self.dome_danger_zone_deg))
            elif key == 'fwhm' and telescopes:
                panels.append(_FwhmPanel(self.main_window, telescopes))
            elif key == 'quality' and telescopes:
                panels.append(_QualityPanel(self.main_window, telescopes))
            elif key == 'phot_zero' and telescopes:
                panels.append(_PhotZeroPanel(self.main_window, telescopes))
            elif key == 'clouds':
                panels.append(_CloudsPanel())
        return panels

    # ---- UI -----------------------------------------------------------------

    def _init_ui(self) -> None:
        self.layout_root = QVBoxLayout(self)
        self.layout_root.setContentsMargins(2, 2, 2, 2)
        self.layout_root.setSpacing(2)

        # Astronomical context strip — three independent labels, justified
        # left (LT) / centre (Sun alt) / right (UT). Background colour
        # encodes sun-altitude phase (day / twilight / night).
        label_font = QtGui.QFont('Arial', 22 if self.vertical else 19)
        label_font.setBold(True)
        self.label_ephem = QFrame()  # parent frame holds the alert colour
        self.label_ephem.setStyleSheet(
            "QFrame { background-color: #2a2a2a; border-radius: 4px; }"
            "QLabel { background-color: transparent; color: #e0e0e0; }"
        )
        self.label_lt = QLabel('LT'); self.label_lt.setFont(label_font)
        self.label_sun = QLabel('Sun'); self.label_sun.setFont(label_font)
        self.label_sun.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.label_ut = QLabel('UT'); self.label_ut.setFont(label_font)
        if self.vertical:
            ephem_layout = QVBoxLayout(self.label_ephem)
            for lbl in (self.label_lt, self.label_sun, self.label_ut):
                lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
                ephem_layout.addWidget(lbl)
        else:
            ephem_layout = QHBoxLayout(self.label_ephem)
            ephem_layout.setContentsMargins(10, 4, 10, 4)
            ephem_layout.addWidget(self.label_lt)
            ephem_layout.addStretch(1)
            ephem_layout.addWidget(self.label_sun)
            ephem_layout.addStretch(1)
            ephem_layout.addWidget(self.label_ut)

        self.figure = Figure(constrained_layout=False)
        ck.style_figure(self.figure)
        self.canvas = FigureCanvas(self.figure)

        if self.vertical:
            hbox = QHBoxLayout()
            hbox.addWidget(self.label_ephem, 1)
            hbox.addWidget(self.canvas, 9)
            # stretch=1 so the hbox (and thus the canvas) fills the panel
            # row that ``MainWindow`` allocates via ``panel_rows`` —
            # without this the row stretch is wasted because the widget
            # only claims its content's minimum height.
            self.layout_root.addLayout(hbox, 1)
        else:
            self.layout_root.addWidget(self.label_ephem)
            self.layout_root.addWidget(self.canvas, 1)
        if not self.show_time:      # the labels are still updated, just not shown
            self.label_ephem.hide()

        self._build_panel_axes()
        self.canvas.draw_idle()

        self._update_ephem()

    # ---- async init ---------------------------------------------------------

    def _build_panel_axes(self) -> None:
        """Lay out panels: vertical-screen → 2-column grid (column-major
        stacks); horizontal → single column squeezed stack."""
        n = len(self.panels)
        if n == 0:
            return
        if self.vertical:
            n_cols = 2
            n_rows = max(1, _math.ceil(n / n_cols))
            raw = ck.make_grid_axes(self.figure, n_rows, n_cols)
            # Walk column-major so each column reads as its own
            # top-to-bottom stack of related charts.
            ordered = [raw[r * n_cols + c]
                       for c in range(n_cols)
                       for r in range(n_rows)]
            for panel, ax in zip(self.panels, ordered):
                panel.init_axes(ax)
            # Format the hour x-axis on the bottom of each column.
            for c in range(n_cols):
                idx = c * n_rows + (n_rows - 1)
                if idx < len(ordered):
                    ck.format_hour_xaxis(ordered[idx])
        else:
            axes = ck.make_stacked_axes(self.figure, n)
            if self.value_tiles:
                for panel, tile in zip(self.panels, ck.add_value_tiles(self.figure, axes, width=self.value_tile_width,
                                                                      side=self.value_tiles)):
                    panel.tile_ax = tile
            for panel, ax in zip(self.panels, axes):
                panel.init_axes(ax)
            if axes:
                ck.format_hour_xaxis(axes[-1])
        if not self.show_values:
            self._hide_overlays()

    def _hide_overlays(self) -> None:
        """Big live numbers off (``show_values = false``): every panel keeps its overlays (``ck.big_overlay`` Text) in
        attributes named ``_overlay*``; hidden, they are still updated - set_text does not show them again."""
        for panel in self.panels:
            for name, value in vars(panel).items():
                if name.startswith('_overlay') and hasattr(value, 'set_visible'):
                    value.set_visible(False)

    def _schedule_draw(self) -> None:
        """Coalesce canvas redraws so a flood of NATS messages doesn't
        translate to a flood of repaints. Caps draws at ~10 Hz."""
        if self._draw_pending:
            return
        self._draw_pending = True
        QtCore.QTimer.singleShot(self._draw_interval_ms, self._do_draw)

    def _do_draw(self) -> None:
        import time as _time
        self._draw_pending = False
        # Hydration tracing: per-panel render time + canvas draw. Keep
        # the threshold tight (≥10 ms total or ≥5 ms in a single panel)
        # so creeping render cost during history replay is visible
        # before it dominates the budget.
        t0 = _time.perf_counter()
        per_panel = []
        for p in self.panels:
            t1 = _time.perf_counter()
            try:
                p.render()
            except Exception as e:
                logger.warning(f"panel render failed for {type(p).__name__}: {e}")
            dt = (_time.perf_counter() - t1) * 1000.0
            if dt > 5.0:
                per_panel.append((type(p).__name__, dt))
        self.canvas.draw_idle()
        total_ms = (_time.perf_counter() - t0) * 1000.0
        if total_ms > 10.0 or per_panel:
            details = ", ".join(f"{name}={dt:.0f}ms" for name, dt in per_panel)
            logger.debug(f"[render] {total_ms:.0f}ms total" +
                        (f" ({details})" if details else ""))

    def _schedule_next_sunset_reset(self) -> None:
        """Arm a one-shot timer for the next OCM sunset, at which point
        pipeline-driven panels (FWHM, Quality, PhotZero) wipe their
        buffers so each observing night starts fresh."""
        try:
            sunset = _next_sunset_utc()
        except Exception as e:
            logger.warning(f"Failed to compute next sunset; reset disabled: {e}")
            return
        now = datetime.datetime.now(datetime.timezone.utc)
        delay_s = max(60.0, (sunset - now).total_seconds())
        delay_ms = min(int(delay_s * 1000), 2_147_000_000)  # QTimer takes int32 ms
        logger.info(
            f"Next sunset reset scheduled at {sunset.isoformat()} "
            f"(in {delay_s/3600:.2f} h)")
        QtCore.QTimer.singleShot(delay_ms, self._do_sunset_reset)

    def _do_sunset_reset(self) -> None:
        # New night: from now on only points newer than this sunset count.
        self._night_start = _current_night_start_utc()
        n = 0
        for p in self.panels:
            # Only panels driven by per-night pipeline streams.
            if p.needs_faststat or p.needs_zdf or p.needs_zero_monitor or p.needs_clouds:
                try:
                    p.on_session_reset()
                    n += 1
                except Exception as e:
                    logger.warning(
                        f"on_session_reset failed for {type(p).__name__}: {e}")
        if n:
            logger.info(f"Sunset reset: cleared {n} pipeline panel(s)")
            self._schedule_draw()
        # Re-arm for tomorrow.
        self._schedule_next_sunset_reset()

    @asyncSlot()
    async def async_init(self):
        await create_task(self._observatory_config_resolver(), 'weather_config_resolver')
        if any(p.needs_weather_history for p in self.panels):
            await create_task(self._weather_history_loop(), 'weather_history_reader')
        if any(p.needs_power_history for p in self.panels):
            await create_task(self._power_history_loop(), 'weather_power_reader')
        if any(p.needs_water_history for p in self.panels):
            await create_task(self._water_history_loop(), 'weather_water_reader')
        if any(p.live_subject_kind == 'weather' for p in self.panels):
            try:
                await self.main_window.run_reader(
                    clb=self._weather_status_callback,
                    subject=self.weather_subject, deliver_policy='last',
                )
            except Exception as e:
                logger.warning(f"Failed to register weather status reader: {e}")
        if any(p.live_subject_kind == 'power' for p in self.panels):
            try:
                await self.main_window.run_reader(
                    clb=self._power_status_callback,
                    subject=self.power_subject, deliver_policy='last',
                )
            except Exception as e:
                logger.warning(f"Failed to register power status reader: {e}")

        telescopes = list(getattr(self.main_window, 'telescope_names', []))
        if any(p.needs_dome_state for p in self.panels) and telescopes:
            for tel in telescopes:
                await create_task(self._dome_status_loop(tel), f'weather_dome_{tel}')
        if any(p.needs_mount_az for p in self.panels) and telescopes:
            for tel in telescopes:
                await create_task(self._mount_az_loop(tel), f'weather_mount_az_{tel}')
        if any(p.needs_faststat for p in self.panels) and telescopes:
            for tel in telescopes:
                await create_task(self._pipeline_faststat_loop(tel),
                                  f'weather_faststat_{tel}')
        if any(p.needs_zdf for p in self.panels) and telescopes:
            for tel in telescopes:
                await create_task(self._pipeline_zdf_loop(tel),
                                  f'weather_zdf_{tel}')
        if any(p.needs_zero_monitor for p in self.panels) and telescopes:
            for tel in telescopes:
                await create_task(self._zero_monitor_loop(tel),
                                  f'weather_zerolc_{tel}')
        if any(p.needs_clouds for p in self.panels):
            await create_task(self._clouds_loop(), 'weather_clouds')
        if any(p.needs_faststat or p.needs_zdf or p.needs_zero_monitor or p.needs_clouds
               for p in self.panels):
            self._schedule_next_sunset_reset()

    # ---- readers ------------------------------------------------------------

    async def _observatory_config_resolver(self):
        """One-shot watcher: re-stamp telescope colours and wind zones once nats_cfg arrives.

        Panels are constructed synchronously during MainWindow.__init__ —
        before MainWindow.async_init has finished its single_read on
        ``tic.config.observatory`` — so the first paint uses
        chart_kit fallback colours and thresholds. This task polls until
        the live config is available, then applies the published config
        to every panel that defines a config or restamp hook.
        """
        import asyncio
        for _ in range(120):  # ~60 s of patience, then give up
            cfg = getattr(self.main_window, 'nats_cfg', None) or {}
            if cfg.get('config', {}).get('telescopes') or cfg.get('config', {}).get('site'):
                break
            await asyncio.sleep(0.5)
        else:
            logger.warning('nats_cfg never arrived — sticking with fallback colours and wind limits')
            return
        updated = 0
        for p in self.panels:
            on_config = getattr(p, 'on_observatory_config', None)
            restamp = getattr(p, 'restamp_telescope_colors', None)
            if callable(on_config):
                on_config(cfg)
            if callable(restamp):
                restamp()
            updated += callable(on_config) or callable(restamp)
        if updated:
            self._schedule_draw()
            logger.info(f'Applied observatory config to {updated} panel(s)')

    async def _weather_history_loop(self):
        await self._dual_day_history_loop(
            subject=self.weather_subject,
            hook=lambda p, hour, ts, msm, is_yesterday:
                p.on_weather(hour, ts, msm, is_yesterday=is_yesterday),
            panel_filter=lambda p: p.needs_weather_history,
        )

    async def _power_history_loop(self):
        await self._dual_day_history_loop(
            subject=self.power_subject,
            hook=lambda p, hour, ts, msm, is_yesterday:
                p.on_power(hour, ts, msm, is_yesterday=is_yesterday),
            panel_filter=lambda p: p.needs_power_history,
        )

    async def _water_history_loop(self):
        await self._dual_day_history_loop(
            subject=self.water_subject,
            hook=lambda p, hour, ts, msm, is_yesterday:
                p.on_water(hour, ts, msm, is_yesterday=is_yesterday),
            panel_filter=lambda p: p.needs_water_history,
            ts_from_nats=True,      # the water meter writes ts in Chile local time
            history_hours=24.0,     # it publishes every second - replay only the last 24 h (~86k messages)
        )

    async def _dual_day_history_loop(self, subject: str, hook,
                                     panel_filter, ts_from_nats: bool = False,
                                     history_hours: Optional[float] = None) -> None:
        """Stream today + yesterday history for a ``measurements`` subject.

        Replays from yesterday-midnight via ``by_start_time``; rolls
        panels over at UTC midnight. ``hook`` is called as
        ``hook(panel, hour, ts, msm, is_yesterday)``.

        Both data dispatch and the midnight rollover are filtered to
        panels that opt into THIS subject's history (``panel_filter``).
        That is critical: with two history loops (weather + power) both
        observing the UTC midnight crossing, an unfiltered rollover
        would fire twice, the second one wiping the just-saved
        yesterday-data with the new (still-empty) today-data and
        explaining the "no yesterday-shadow curves" symptom on
        long-running deployments.
        """
        import time as _time
        msg = Messenger()
        today_midnight = _today_midnight_utc()
        yesterday_midnight = today_midnight - datetime.timedelta(days=1)
        replay_from = yesterday_midnight
        if history_hours is not None:       # shorter replay (the rest of yesterday's line stays empty)
            replay_from = max(replay_from, datetime.datetime.now(datetime.timezone.utc)
                              - datetime.timedelta(hours=history_hours))
        rdr = msg.get_reader(subject,
                             deliver_policy='by_start_time',
                             opt_start_time=replay_from)
        logger.info(f"Subscribed to {subject} (history from {replay_from.isoformat()})")
        # Hydration tracing — split per-message cost into three buckets
        # so we can see which one dominates:
        #   * t_wait  — time stuck in `async for` waiting for the next
        #               message (NATS replay throughput).
        #   * t_hook  — time in the panel hook (binning + balance maths).
        #   * t_other — parse + bookkeeping overhead.
        t_start = _time.perf_counter()
        n_msgs = 0
        n_yest = 0
        n_today = 0
        last_log_n = 0
        last_log_t = t_start
        sum_wait = 0.0
        sum_hook = 0.0
        caught_up = False
        t_loop_top = _time.perf_counter()
        async for data, meta in rdr:
            t_msg_arrived = _time.perf_counter()
            sum_wait += t_msg_arrived - t_loop_top
            try:
                now = datetime.datetime.now(datetime.timezone.utc)
                if now.date() > today_midnight.date():
                    today_midnight = _today_midnight_utc()
                    yesterday_midnight = today_midnight - datetime.timedelta(days=1)
                    for p in self.panels:
                        if panel_filter(p):
                            p.on_midnight_rollover()
                    logger.info(f"Midnight rollover triggered by {subject}")
                if ts_from_nats:    # the NATS (JetStream) time instead of the sender's ts
                    ts = datetime.datetime(*meta['nats']['timestamp'][:6], tzinfo=datetime.timezone.utc)
                else:
                    ts = dt_ensure_datetime(data['ts'])
                msm = data['measurements']
                # The replay starts by message time; a measurement older than
                # yesterday (late/re-sent message) has no place on either the
                # yesterday or the today line - drawn by its hour it would land
                # on "yesterday" at a wrong day.
                if ts < yesterday_midnight or ts > now + datetime.timedelta(minutes=10):
                    logger.info(f"{subject}: measurement skipped - ts {ts.isoformat()} "
                                f"outside yesterday/today")
                    t_loop_top = _time.perf_counter()
                    continue
                hour = ts.hour + ts.minute / 60.0 + ts.second / 3600.0
                is_yesterday = ts < today_midnight
                t_hook_start = _time.perf_counter()
                for p in self.panels:
                    if panel_filter(p):
                        hook(p, hour, ts, msm, is_yesterday)
                sum_hook += _time.perf_counter() - t_hook_start
                self._schedule_draw()
                n_msgs += 1
                if is_yesterday:
                    n_yest += 1
                else:
                    n_today += 1
                if not caught_up and (now - ts).total_seconds() < 30.0:
                    elapsed = _time.perf_counter() - t_start
                    other = max(0.0, elapsed - sum_wait - sum_hook)
                    logger.debug(
                        f"[hydration] {subject} caught up after {n_msgs} msgs "
                        f"({n_yest} yesterday + {n_today} today) in {elapsed:.1f}s "
                        f"— wait={sum_wait:.1f}s hook={sum_hook:.1f}s other={other:.1f}s")
                    caught_up = True
                if n_msgs - last_log_n >= 250:
                    now_perf = _time.perf_counter()
                    rate = (n_msgs - last_log_n) / (now_perf - last_log_t)
                    logger.debug(
                        f"[hydration] {subject} {n_msgs} msgs "
                        f"({n_yest}y/{n_today}t), last ts={ts.isoformat()}, "
                        f"recent rate={rate:.0f} msg/s, "
                        f"cum wait={sum_wait:.1f}s hook={sum_hook:.2f}s")
                    last_log_n = n_msgs
                    last_log_t = now_perf
            except (LookupError, TypeError, ValueError):
                continue
            t_loop_top = _time.perf_counter()

    async def _weather_status_callback(self, data, meta) -> bool:
        try:
            msm = data['measurements']
        except (KeyError, TypeError):
            return True
        for p in self.panels:
            if p.live_subject_kind == 'weather':
                p.on_live_summary(msm)
        self._schedule_draw()
        return True

    async def _power_status_callback(self, data, meta) -> bool:
        try:
            msm = data['measurements']
        except (KeyError, TypeError):
            return True
        for p in self.panels:
            if p.live_subject_kind == 'power':
                p.on_live_summary(msm)
        self._schedule_draw()
        return True

    async def _dome_status_loop(self, tel: str):
        try:
            r = get_reader(f'tic.status.{tel}.dome.shutterstatus', deliver_policy='last')
            async for data, meta in r:
                try:
                    val = data['measurements'][f'{tel}.dome.shutterstatus']
                except (KeyError, TypeError):
                    continue
                # 0 = OPEN per pages/telescopes.py — anything else is "not open"
                shutter_open = (val == 0) if val is not None else None
                for p in self.panels:
                    p.on_dome_state(tel, shutter_open)
                self._schedule_draw()
        except Exception as e:
            logger.warning(f"dome status reader [{tel}] failed: {e}")

    async def _mount_az_loop(self, tel: str):
        try:
            r = get_reader(f'tic.telemetry.{tel}.mount.azimuth', deliver_policy='last')
            async for data, meta in r:
                try:
                    msm = data['measurements']
                    az = float(next(iter(msm.values())))
                except (KeyError, TypeError, ValueError, StopIteration):
                    continue
                hour = _hour_now_utc()
                for p in self.panels:
                    p.on_mount_az(tel, az, hour)
                self._schedule_draw()
        except Exception as e:
            logger.warning(f"mount.azimuth reader [{tel}] failed: {e}")

    async def _pipeline_faststat_loop(self, tel: str):
        try:
            r = get_reader(f'tic.status.{tel}.fits.pipeline.faststat',
                           deliver_policy='by_start_time',
                           opt_start_time=_current_night_start_utc())
            async for data, meta in r:
                raw = data.get('raw') if isinstance(data, dict) else None
                if not raw:
                    continue
                header = raw.get('header') or {}
                hour = self._point_hour(_dt_from_iso(header.get('DATE-OBS')), meta,
                                        f"pipeline.faststat [{tel}]",
                                        {'DATE-OBS': header.get('DATE-OBS'),
                                         'fits_id': raw.get('fits_id') or header.get('FNAME')})
                if hour is None:
                    continue
                for p in self.panels:
                    p.on_faststat(tel, hour, raw)
                self._schedule_draw()
        except Exception as e:
            logger.warning(f"pipeline.faststat reader [{tel}] failed: {e}")

    async def _pipeline_zdf_loop(self, tel: str):
        try:
            r = get_reader(f'tic.status.{tel}.fits.pipeline.zdf',
                           deliver_policy='by_start_time',
                           opt_start_time=_current_night_start_utc())
            async for data, meta in r:
                content = data.get('zdf') if isinstance(data, dict) else None
                if not content:
                    continue
                header = content.get('header') or {}
                hour = self._point_hour(_dt_from_iso(header.get('DATE-OBS')), meta,
                                        f"pipeline.zdf [{tel}]",
                                        {'DATE-OBS': header.get('DATE-OBS'),
                                         'fits_id': content.get('fits_id') or header.get('FNAME')})
                if hour is None:
                    continue
                for p in self.panels:
                    p.on_zdf(tel, hour, content)
                self._schedule_draw()
        except Exception as e:
            logger.warning(f"pipeline.zdf reader [{tel}] failed: {e}")

    async def _zero_monitor_loop(self, tel: str):
        try:
            r = get_reader(f'tic.status.{tel}.zero_monitor.lc',
                           deliver_policy='by_start_time',
                           opt_start_time=_current_night_start_utc())
            async for data, meta in r:
                if not isinstance(data, dict):
                    continue
                # zero_monitor (oca-fits-proc) publishes the newest point of
                # the night it processed - not necessarily tonight (light
                # curve recomputed for an old night, force_night,
                # zero_monitor_all). The message is fresh, the point is not,
                # so filter on the point's own oca_jd, not on the message time.
                hour = self._point_hour(_dt_from_oca_jd(data.get('oca_jd')), meta,
                                        f"zero_monitor.lc [{tel}]", data)
                if hour is None:
                    continue
                logger.info(
                    f"zero_monitor.lc [{tel}] point: "
                    f"zero_value={data.get('zero_value')} "
                    f"filter={data.get('filter')} "
                    f"oca_jd={data.get('oca_jd')} hour={hour:.3f} | "
                    f"full={data!r}")
                for p in self.panels:
                    p.on_zero_monitor(tel, hour, data)
                self._schedule_draw()
        except Exception as e:
            logger.warning(f"zero_monitor.lc reader [{tel}] failed: {e}")

    def _point_hour(self, dt: Optional[datetime.datetime], meta, what: str,
                    info: Any) -> Optional[float]:
        """UTC hour of day at which a pipeline point is drawn, or None to drop it.

        The readers replay from the night start by *message* time, but a
        message published tonight can describe an old frame (reprocessing,
        zero_monitor of an older night - see the vault note on zero_monitor).
        Turning only the point's time into an hour of day would put such a
        point on tonight's axis, so the point's own date is checked first.
        Without a usable point time the message time (then "now") is used,
        it is always tonight.
        """
        if dt is None:
            dt = _dt_from_meta(meta) or datetime.datetime.now(datetime.timezone.utc)
        else:
            if self._night_start is None:
                self._night_start = _current_night_start_utc()
            now = datetime.datetime.now(datetime.timezone.utc)
            if not (self._night_start <= dt <= now + datetime.timedelta(minutes=10)):
                logger.info(
                    f"{what} point skipped - not from the current night "
                    f"({dt:%Y-%m-%d %H:%M:%S} UTC, night from "
                    f"{self._night_start:%Y-%m-%d %H:%M} UTC) | {info!r}")
                return None
        return dt.hour + dt.minute / 60.0 + dt.second / 3600.0

    async def _clouds_loop(self):
        try:
            r = get_reader(CLOUDS_SUBJECT, deliver_policy='by_start_time',
                           opt_start_time=_current_night_start_utc())
            async for data, meta in r:
                if not isinstance(data, dict):
                    continue
                hour = self._point_hour(_dt_from_iso(data.get('time')), meta,
                                        "allsky clouds", {'time': data.get('time'),
                                                          'frame': data.get('frame')})
                if hour is None:
                    continue
                for p in self.panels:
                    p.on_clouds(hour, data)
                self._schedule_draw()
        except Exception as e:
            logger.warning(f"allsky clouds reader failed: {e}")

    # ---- ephemeris label ----------------------------------------------------

    def _update_ephem(self):
        lt, sun_alt, ut = _ephemeris_parts()
        if sun_alt > -2.0:
            colour = '#7a3a3a'
        elif sun_alt > -18.0:
            colour = '#7a6a20'
        else:
            colour = '#2a4a30'
        self.label_ephem.setStyleSheet(
            f"QFrame {{ background-color: {colour}; border-radius: 4px; }}"
            "QLabel { background-color: transparent; color: #f0f0f0; }"
        )
        self.label_lt.setText(f"LT: {lt}")
        self.label_sun.setText(f"Sun: {sun_alt:.1f}°")
        self.label_ut.setText(f"UT: {ut}")
        QtCore.QTimer.singleShot(1000, self._update_ephem)


def _as_utc(dt: Optional[datetime.datetime]) -> Optional[datetime.datetime]:
    """Tz-aware UTC datetime; a naive one (FITS DATE-OBS) is taken as UTC."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _dt_from_iso(iso: Optional[str]) -> Optional[datetime.datetime]:
    if not iso:
        return None
    try:
        return _as_utc(datetime.datetime.fromisoformat(str(iso)))
    except (TypeError, ValueError):
        return None


def _dt_from_meta(meta) -> Optional[datetime.datetime]:
    try:
        return _as_utc(dt_from_array(meta['ts']))
    except (LookupError, TypeError, ValueError):
        return None


def _dt_from_oca_jd(oca_jd) -> Optional[datetime.datetime]:
    """Convert oca_jd (pyaraucaria-internal) → tz-aware UTC datetime, if possible.

    Keeps the date, so callers can tell whether a point belongs to the
    current night (an hour of day alone cannot).
    """
    if oca_jd is None:
        return None
    try:
        from pyaraucaria.date import get_jd_from_oca_jd  # type: ignore
    except ImportError:
        return None
    try:
        jd = float(get_jd_from_oca_jd(oca_jd=oca_jd))
        return AstropyTime(jd, format='jd', scale='utc').to_datetime(
            timezone=datetime.timezone.utc)
    except (ValueError, TypeError):
        return None


widget_class = WeatherDataWidget
