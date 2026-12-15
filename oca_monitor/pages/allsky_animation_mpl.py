import asyncio
import datetime
import logging
import os
from typing import Any

from PyQt6.QtWidgets import QWidget, QVBoxLayout
from PyQt6.QtCore import QTimer
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg as FigureCanvas
from matplotlib.figure import Figure
from matplotlib.patches import Arrow
import matplotlib.pyplot as plt
import math
import numpy as np
from PIL import Image

from qasync import asyncSlot
from serverish.base.task_manager import create_task
from serverish.messenger import get_reader

from oca_monitor.image_display import ImageDisplay
from oca_monitor.widgets import chart_kit as ck

logger = logging.getLogger(__name__.rsplit('.')[-1])

# Camera model of the allsky frames (lastimage*.jpg are the archive frames): (x0, y0, theta, k1, k2),
# z = 90 - alt, r = k1 z + k2 z^3, x = x0 + r sin(az + theta), y = y0 - r cos(az + theta) (allsky_lib.CAMERA_PARAMS).
# Since 2026-11-06 the frames have north straight up (process_ocm rotates by -39.1 deg); before: theta -9.094.
CAMERA_PARAMS = (611.18, 623.42, 0.031, 6.21458, -3.7e-05)
STATE_COLORS = {'clear': '#4caf50', 'veil': '#ffc107', 'thin': '#ffc107', 'cloudy': '#ff7043', 'overcast': '#e53935',
                'twilight': '#90caf9'}     # twilight: Sun above -18 deg, clouds not measured (blue as TOI's UT)
MARKS_GRID = 4      # the marks of allsky_overwatch are on every 4th pixel of the frame
# telescope dots; wg25 since 2026-11-14. Colours from the observatory config (style.color, ck.telescope_color)
TELESCOPES = ['wk06', 'zb08', 'jk15', 'wg25']
VEIL_RING_ALT = 30.0    # deg; a veil is drawn as a dashed yellow circle here (the edge of the sky allsky_overwatch analyses)


class AllskyAnimationMplWidget(QWidget):
    def __init__(self, main_window, allsky_dir='/data/misc/allsky/', vertical_screen=False,
                 clouds_subject='data.overwatch.oca.allsky.clouds', clouds=True,
                 wind_subject='telemetry.weather.davis', telescopes=None, **kwargs):
        super().__init__()
        self.main_window = main_window
        self.dir = allsky_dir
        self.clouds_subject = clouds_subject
        self.show_clouds = bool(clouds)     # False: the plain frames (telescopes and wind only), no allsky_overwatch
        # wind direction read here: main_window.winddir was set only by the old wind / buttons_controlroom pages,
        # which no production env runs, so the arrow stood still at 0 deg
        self.wind_subject = wind_subject
        self.winddir = None         # deg from Davis; None - no arrow
        # telescope positions read here too (2026-11-14): main_window.telescopes_az / _alt were set only by the
        # telescopes page, so screens without it (monitor3) had no dots; tel -> {'azimuth': deg, 'altitude': deg},
        # None = unknown (no message yet, or a pms "gaps" tombstone)
        self.telescopes = list(telescopes or TELESCOPES)
        self.tel_pos = {t: {'azimuth': None, 'altitude': None} for t in self.telescopes}
        self.camera = CAMERA_PARAMS
        self.clouds = {}            # (file size, mtime) -> allsky_overwatch message of that frame (last few)
        self.unmatched = set()      # (file size, mtime) of frames drawn before their message came
        self.display = None
        self.freq = 500
        self.vertical = bool(vertical_screen)
        self.counter = 0
        self.initUI()
        logger.info(f"AllskyAnimationMplWidget init setup done")

    def initUI(self):
        self.layout = QVBoxLayout(self)
        self.figure = Figure()
        self.canvas = FigureCanvas(self.figure)
        self.layout.addWidget(self.canvas, 1)
        QTimer.singleShot(0, self.async_init)
        # logger.info(f"AllskyAnimationMplWidget UI setup done")

    def sky_xy(self, alt, az):
        """Pixel (x, y) of a sky position (alt, az in deg, az from N through E) on the allsky frame."""
        x0, y0, theta, k1, k2 = self.camera
        z = 90. - alt
        r = k1 * z + k2 * z ** 3
        a = math.radians(az + theta)
        return x0 + r * math.sin(a), y0 - r * math.cos(a)

    @staticmethod
    def same_frame(a, b):
        """(size, mtime) of an archive frame and of a lastimage*.jpg: the same bytes, written a few s later."""
        return a[0] == b[0] and abs(a[1] - b[1]) < 60

    def frame_clouds(self, image_path):
        """allsky_overwatch message of this frame (matched by file size and mtime), or None."""
        try:
            st = os.stat(image_path)
        except OSError:
            return None
        frame = (st.st_size, st.st_mtime)
        for key, data in self.clouds.items():
            if self.same_frame(key, frame):
                return data
        self.unmatched = {f for f in self.unmatched if abs(f[1] - frame[1]) < 3600}     # no messages by day: keep it small
        self.unmatched.add(frame)
        return None

    def draw_clouds(self, ax, image_path):
        """Marks of this frame from allsky_overwatch (<frame>_marks.png on every MARKS_GRID-th pixel of the frame: 1 yellow,
        2 red, 3 Moon): yellow outline = cirrus, semi-transparent or uncertain cloud, red outline = cloud that hides
        everything, light cyan area = the Moon, where nothing is detected; a veil (the whole sky dimmed) as a dashed yellow
        circle at VEIL_RING_ALT, not painted over the frame; the sky state in the corner. The service keeps only the pictures of its last frames, enough for the lastimage*.jpg window."""
        data = self.frame_clouds(image_path)
        if data is None:
            return
        path = (data.get('files') or {}).get('marks')
        twilight = data.get('twilight')
        if path and os.path.exists(path):
            codes = np.array(Image.open(path))
            gy, gx = np.mgrid[0:codes.shape[0], 0:codes.shape[1]] * MARKS_GRID
            # yellow outline = the whole cloud (yellow + red codes), red outline on top = its opaque part; where the red
            # part touches clear sky the red line covers the yellow one (2026-11-12: outline instead of a yellow fill;
            # thinner and softer than the red one)
            yellow = ((codes == 1) | (codes == 2)) & (not twilight)     # twilight: clouds not measured, Moon only
            if yellow.any():
                ax.contour(gx, gy, yellow.astype(float), levels=[0.5], colors='yellow', linewidths=1.3, alpha=0.6)
            if (codes == 3).any():
                ax.contourf(gx, gy, (codes == 3).astype(float), levels=[0.5, 1.5], colors='cyan', alpha=0.3)
            if (codes == 2).any() and not twilight:
                ax.contour(gx, gy, (codes == 2).astype(float), levels=[0.5], colors='red', linewidths=2)
        state = 'twilight' if twilight else 'veil' if data.get('veil') and data['state'] == 'thin' else data['state']
        if state == 'veil':
            az = np.linspace(0., 360., 361)
            ax.plot(*zip(*(self.sky_xy(VEIL_RING_ALT, a) for a in az)), color='yellow', linestyle=(0, (6, 6)), linewidth=2)
        ax.text(1230, 30, f"{state}  {data['time'][11:16]} UT",
                color=STATE_COLORS.get(state, 'white'), fontsize=12, ha='right')

    def calc_wind_arrow(self, x_0, y_0, r, r_prim):
        # the frame is shown as the camera takes it (north turned by theta), so the arrow is turned by theta too
        a = math.radians(270. - (self.winddir + self.camera[2]))
        x, y = x_0 - r * math.cos(a), y_0 + r * math.sin(a)
        x_prim, y_prim = x_0 - r_prim * math.cos(a), y_0 + r_prim * math.sin(a)
        return x, y, x_prim - x, y_prim - y

    def _mount_callback(self, tel, axis):
        async def clb(data, meta) -> bool:
            try:
                v = next(iter((data.get('measurements') or {}).values()), None)
                self.tel_pos[tel][axis] = None if v is None else float(v)
            except (TypeError, ValueError, AttributeError):
                self.tel_pos[tel][axis] = None
            return True
        return clb

    async def _wind_callback(self, data, meta) -> bool:
        try:
            self.winddir = float(data['measurements']['wind_dir_deg'])
        except (KeyError, TypeError, ValueError):
            pass
        return True

    # def update(self):
    #     lista = os.popen('ls -tr '+self.dir+'lastimage*.jpg').read().split('\n')[:-1]
    #     if len(lista) > 0:
    #         try:
    #         #if True:
    #             self.figure.clf()
    #             ax = self.figure.add_subplot(111)
    #             image = plt.imread(lista[self.counter])
    #             ax.imshow(image)
    #
    #             try:
    #                 for t in self.main_window.telescope_names:
    #                     if self.main_window.telescopes_alt and self.main_window.telescopes_az:
    #                         if t in self.main_window.telescopes_alt.keys() and t in self.main_window.telescopes_az.keys():
    #                             x,y = self.calc_tel_xy(625,625,float(self.main_window.telescopes_alt[t]),float(self.main_window.telescopes_az[t]))
    #                             if t == "wk06":
    #                                 ax.plot(x,y,"o", color='#14AD4E')
    #                                 ax.text(10,30,"wk06", color='#14AD4E', fontsize = 12)
    #                             if t == "zb08":
    #                                 ax.plot(x, y, "o", color='#0082E8')
    #                                 ax.text(10, 70, "zb08", color='#0082E8', fontsize=12)
    #                             if t == "jk15":
    #                                 ax.plot(x, y, "o", color='#67F4F5')
    #                                 ax.text(10, 110, "jk15", color='#67F4F5', fontsize=12)
    #             except Exception as e:
    #                 print(f"EXCEPTION 32: {e}")
    #
    #
    #             x_arrow,y_arrow,dx_arrow,dy_arrow = self.calc_wind_arrow(600,600,550.,500.)
    #             wind_arrow = Arrow(x_arrow,y_arrow,dx_arrow,dy_arrow,width=20.,color="magenta")
    #             ax.add_artist(wind_arrow)
    #             ax.axis('off')
    #
    #             self.canvas.draw()
    #
    #             self.counter = self.counter + 1
    #             if self.counter == len(lista):
    #                 self.counter = 0
    #         except:
    #             pass
    #
    #
    #
    #     QTimer.singleShot(self.freq, self.update)
    #     self._change_update_time()
    #
    # def _change_update_time(self):
    #     self.freq = 2000

    async def image_instance(self, image_path: str) -> Any:

        figure = Figure(facecolor='black')
        figure.clf()
        ax = figure.add_subplot(111)
        image = plt.imread(image_path)
        ax.imshow(image)

        # one telescope without a position (no message yet, pms tombstone) must not hide the others
        for i, t in enumerate(self.telescopes):
            try:
                pos = self.tel_pos[t]
                if pos['altitude'] is None or pos['azimuth'] is None:
                    continue
                x, y = self.sky_xy(pos['altitude'], pos['azimuth'])
                color = ck.telescope_color(self.main_window, t)
                ax.plot(x, y, "o", color=color)
                ax.text(10, 30 + 40 * i, t, color=color, fontsize=12)
            except Exception as e:
                logger.warning(f'allsky telescope {t}: not drawn: {e!r}')

        if self.show_clouds:
            try:
                self.draw_clouds(ax, image_path)
            except Exception as e:
                logger.warning(f'allsky clouds overlay failed: {e!r}')

        if self.winddir is not None:      # redrawn with the frames, i.e. at each new frame (~2.4 min)
            x_arrow, y_arrow, dx_arrow, dy_arrow = self.calc_wind_arrow(self.camera[0], self.camera[1], 550., 500.)
            ax.add_artist(Arrow(x_arrow, y_arrow, dx_arrow, dy_arrow, width=20., color="magenta"))
        ax.axis('off')

        figure.tight_layout()
        canvas = FigureCanvas(figure)

        return canvas

    async def image_display(self, object_to_display: Any):

        self.layout.removeWidget(self.canvas)
        self.canvas.setParent(None)
        self.canvas = object_to_display
        self.layout.insertWidget(0, object_to_display)
        self.canvas.draw()

    async def clouds_reader(self):
        try:
            t0 = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=15)
            reader = get_reader(self.clouds_subject, deliver_policy='by_start_time', opt_start_time=t0)
            async for data, meta in reader:
                try:
                    frame = (int(data['size']), float(data['mtime']))
                except (LookupError, TypeError, ValueError):
                    continue
                self.clouds[frame] = data
                for key in sorted(self.clouds, key=lambda f: f[1])[:-10]:
                    del self.clouds[key]
                # a frame already drawn without its message: draw the frames again
                drawn = [f for f in self.unmatched if self.same_frame(frame, f)]
                if drawn:
                    self.unmatched.difference_update(drawn)
                    if self.display:
                        self.display.force_refresh()
        except (asyncio.CancelledError, asyncio.TimeoutError):
            raise
        except Exception as e:
            logger.warning(f'allsky reader {self.clouds_subject} failed: {e}')

    @asyncSlot()
    async def async_init(self):
        logger.info('Starting allsky display.')
        try:
            await self.main_window.run_reader(clb=self._wind_callback, subject=self.wind_subject, deliver_policy='last')
        except Exception as e:
            logger.warning(f'allsky wind reader {self.wind_subject} failed: {e}')
        for t in self.telescopes:
            for axis in ('azimuth', 'altitude'):
                subject = f'tic.telemetry.{t}.mount.{axis}'
                try:
                    await self.main_window.run_reader(clb=self._mount_callback(t, axis), subject=subject,
                                                      deliver_policy='last')
                except Exception as e:
                    logger.warning(f'allsky reader {subject} failed: {e}')
        if self.show_clouds:
            await create_task(self.clouds_reader(), 'allsky_clouds')
        self.display = display = ImageDisplay(
            name='allsky', images_dir=self.dir, image_display_clb=self.image_display,
            image_instance_clb=self.image_instance, images_prefix='lastimage',
            image_cascade_sec=0.75, image_pause_sec=1.25, refresh_list_sec=10, mode='update_files',
            sort_reverse=True
        )
        await display.display_init()


widget_class = AllskyAnimationMplWidget