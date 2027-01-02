"""Run on an isolated Windows desktop or Xvfb with Openbox. Exercises real SDL controls."""
from pathlib import Path
import tempfile, time, sys, json
from unittest.mock import Mock
from video_window import VideoWindow, VideoOptions
from viewer_controls import Toolbar

with tempfile.TemporaryDirectory() as home:
    settings = Path(home)/"settings.json"
    settings.write_text(json.dumps({"controls": {"shortcut":"F11","opacity":35}}))
    w = VideoWindow(VideoOptions(102,6002,"",settings=str(settings)),6002,None)
    pg = w.pg
    pg.display.init()
    pg.font.init()
    print("Native video", pg.display.get_driver(), pg.display.get_desktop_sizes())
    assert pg.display.get_driver() == ("windows" if sys.platform=="win32" else "x11")
    w.width,w.height=480,320
    w.rfb=Mock()
    w.rfb.images=None
    w.message=None
    w.open_window()
    def settle():
        got=[]
        for _ in range(25):
            got.extend(e.type for e in pg.event.get())
            time.sleep(.01)
        return got
    def mouse(down,pos):
        w.on_input(pg.event.Event(pg.MOUSEBUTTONDOWN if down else pg.MOUSEBUTTONUP, button=1,pos=pos))
    settle()
    w.paint()
    initial=w.screen.get_size()
    print("Window",initial,pg.display.get_window_position())
    for kind in (pg.KEYDOWN,pg.KEYUP):
        w.on_input(pg.event.Event(kind,key=pg.K_F11,mod=0,scancode=68))
    settle()
    w.paint()
    print("Full screen",w.full,pg.display.is_fullscreen(),w.screen.get_size())
    assert w.full and pg.display.is_fullscreen()
    size = w.screen.get_size()
    rect=w.toolbar.rect(size)
    mouse(True,(rect.left+9,rect.centery))
    w.motion((0,0))
    mouse(False,(0,0))
    assert Toolbar(pg,settings,102).anchor==(0.,0.)
    assert Toolbar(pg,settings,103).anchor==(1.,1.)
    w.paint()
    rect=w.toolbar.rect(size)
    for down in (True,False):
        mouse(down,(rect.right-10,rect.centery))
    settle()
    w.paint()
    print("Restored",w.full, pg.display.is_fullscreen(),w.screen.get_size())
    assert not w.full and not pg.display.is_fullscreen()
    assert w.screen.get_size()==initial
    pg.event.clear()
    for down in (True,False):
        mouse(down,w.toolbar.rect(initial).center)
    events = settle()
    print("Minimized",pg.WINDOWMINIMIZED in events)
    assert pg.WINDOWMINIMIZED in events
    w.rfb.pointer.assert_not_called()
    w.rfb.key.assert_not_called()
    pg.quit()
