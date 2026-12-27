# -*- coding: utf-8 -*-
"""Reusable off-screen VTK window for repeated renders in one process.

Making a new vtkRenderer + vtkRenderWindow per render keeps memory: about 36 MB per call plus about 84 MB per
million triangles (phys_footprint, 2026-10-19; Finalize() + del does not release it). One project render script drew a
5.46 M triangle mesh 40 times and memguard killed it at 15 GB. One window reused per process: 2 MB per call,
same pixels.

    import importlib.util, os
    _s = importlib.util.spec_from_file_location('vtk_offscreen', os.path.expanduser('~/.claude/skills/3d-render/scripts/vtk_offscreen.py'))
    vo = importlib.util.module_from_spec(_s); _s.loader.exec_module(vo)
    ren, rw = vo.scene(multisamples=8, background=(1, 1, 1))   # emptied renderer, reused window
    ren.AddActor(actor); ...set camera...
    img = vo.grab(rw, (900, 900))                              # (h, w, 3) uint8, top row first

Load it by file path (above), not by putting this folder on sys.path: the folder holds generic names
(preview.py, tiles.py) that would shadow project modules.
"""
import vtk
from vtk.util import numpy_support as ns

_POOL = {}


def scene(multisamples=8, background=(1, 1, 1)):
    """(renderer, window) for this multisample count, reused across calls. The renderer comes back with no props
    and the given background; the caller sets the camera fully each call (position, focal point, view up,
    projection, scale, clipping range)."""
    key = int(multisamples)
    if key not in _POOL:
        ren = vtk.vtkRenderer()
        rw = vtk.vtkRenderWindow(); rw.SetOffScreenRendering(1); rw.SetMultiSamples(key); rw.AddRenderer(ren)
        _POOL[key] = (ren, rw)
    ren, rw = _POOL[key]
    ren.RemoveAllViewProps(); ren.SetBackground(*background)
    return ren, rw


def grab(rw, size, front=True):
    """Render at size (w, h) and return the image as (h, w, 3) uint8, top row first. front=False reads the back
    buffer (ReadFrontBufferOff): with multisampling the two differ at silhouette edges (up to 72 levels on about
    0.3 % of pixels, 2026-10-20), so a renderer that used ReadFrontBufferOff keeps its pixels only with front=False."""
    rw.SetSize(int(size[0]), int(size[1])); rw.Render()
    wf = vtk.vtkWindowToImageFilter(); wf.SetInput(rw)
    if not front:
        wf.ReadFrontBufferOff()
    wf.Update()
    im = wf.GetOutput(); dims = im.GetDimensions()
    return ns.vtk_to_numpy(im.GetPointData().GetScalars()).reshape(dims[1], dims[0], -1)[::-1, :, :3].copy()


def release():
    """Close every pooled window (optional; process exit does it too)."""
    for ren, rw in _POOL.values():
        rw.Finalize()
    _POOL.clear()
