# -*- coding: utf-8 -*-
"""Abaqus/CAE noGUI helper bundled with JJJieWQD-Cltrl.

Reads one completed ODB in read-only mode and exports real Abaqus contour
frames (S, Mises / U, U1 / U, U2 / U, Magnitude / PEEQ) as PNG files into a
temporary directory supplied by the app.  The app deletes that directory
immediately after assembling the in-memory GIF/PNG preview.

This script runs inside Abaqus/CAE's Python (``abaqus cae noGUI=...``), so it
only uses Abaqus modules and the standard library.
"""
import json
import os
import time
import traceback

OUTDIR = os.environ.get('JJJ_CLOUD_OUTDIR', '')
ODB_PATH = os.environ.get('JJJ_CLOUD_ODB', '')
VAR = os.environ.get('JJJ_CLOUD_VAR', 'mises')
COUNT = int(os.environ.get('JJJ_CLOUD_FRAME_COUNT', '12'))
W = int(os.environ.get('JJJ_CLOUD_WIDTH', '840'))
H = int(os.environ.get('JJJ_CLOUD_HEIGHT', '560'))
MANIFEST = os.path.join(OUTDIR, 'manifest.json')

# variable key -> (Abaqus field label, output position name, refinement or None)
SPECS = {
    'mises': ('S', 'INTEGRATION_POINT', ('INVARIANT', 'Mises')),
    'u1': ('U', 'NODAL', ('COMPONENT', 'U1')),
    'u2': ('U', 'NODAL', ('COMPONENT', 'U2')),
    'umag': ('U', 'NODAL', ('INVARIANT', 'Magnitude')),
    'peeq': ('PEEQ', 'INTEGRATION_POINT', None),
}


def pick_indices(n, count):
    """Pick up to ``count`` evenly spaced indices from ``range(n)``."""
    if n <= 1:
        return [0]
    if n == 2:
        return [1]
    k = max(1, min(int(count), n - 1))
    if k == 1:
        return [n - 1]
    out = []
    for i in range(k):
        idx = int(round(1 + i * (n - 2) / float(k - 1)))
        if idx not in out:
            out.append(idx)
    return out


def write_manifest(info):
    try:
        with open(MANIFEST, 'w', encoding='utf-8') as fh:
            json.dump(info, fh, ensure_ascii=False, indent=2)
    except Exception:
        pass


def main():
    t0 = time.time()
    info = {
        'ok': False,
        'variable': VAR,
        'odb': ODB_PATH,
        'frames': [],
        'times': [],
        'pngs': [],
        'step': '',
        'total_frames': 0,
        'width': W,
        'height': H,
        'available_fields': [],
        'deformation': 'Abaqus default deformed contour display',
    }
    odb = None
    try:
        from abaqus import session
        from abaqusConstants import (
            ON, OFF, CONTOURS_ON_DEF, INTEGRATION_POINT, NODAL, INVARIANT, COMPONENT,
        )
        import visualization  # noqa: F401  (registers the ODB display API)

        if VAR not in SPECS:
            raise ValueError('unsupported contour variable: %s' % VAR)
        if not ODB_PATH or not os.path.isfile(ODB_PATH):
            raise ValueError('ODB file does not exist: %s' % ODB_PATH)

        odb = session.openOdb(name=ODB_PATH, readOnly=True)
        step_names = list(odb.steps.keys())
        usable = []
        for name in step_names:
            try:
                st = odb.steps[name]
                nfr = len(st.frames)
            except Exception:
                continue
            if nfr > 0:
                usable.append((name, st, nfr))
        if not usable:
            raise ValueError('ODB 中没有结果帧（step frames = 0）。该文件可能尚未求解完成或写入被中断。')

        # Prefer the step with the most frames (usually the final loading step).
        step_name, step, n = max(usable, key=lambda item: item[2])
        field_label = SPECS[VAR][0]
        valid = []
        for j in range(n):
            try:
                keys = list(step.frames[j].fieldOutputs.keys())
            except Exception:
                keys = []
            if field_label in keys:
                valid.append(j)

        if not valid:
            last_keys = []
            try:
                last_keys = list(step.frames[n - 1].fieldOutputs.keys())
            except Exception:
                pass
            info['available_fields'] = [str(k) for k in last_keys[:24]]
            raise ValueError(
                '该 ODB 的 %s 步不包含 %s 场，无法导出该云图（最后帧可用场：%s）。'
                % (step_name, field_label, ', '.join(str(k) for k in last_keys[:12]) or '无')
            )

        # Skip t=0 when there are enough real result frames (initial zero state).
        if len(valid) > 2:
            try:
                if float(step.frames[valid[0]].frameValue) == 0.0:
                    valid = valid[1:]
            except Exception:
                pass
        if len(valid) >= 3:
            choose = pick_indices(len(valid), COUNT)
            idxs = [valid[j] for j in choose]
        else:
            idxs = list(valid)

        vp = session.viewports['Viewport: 1']
        vp.setValues(displayedObject=odb)
        vp.odbDisplay.display.setValues(plotState=(CONTOURS_ON_DEF,))

        label, pos_name, refine = SPECS[VAR]
        symbols = {
            'INTEGRATION_POINT': INTEGRATION_POINT,
            'NODAL': NODAL,
            'INVARIANT': INVARIANT,
            'COMPONENT': COMPONENT,
        }
        kwargs = {'variableLabel': label, 'outputPosition': symbols[pos_name]}
        if refine is not None:
            kwargs['refinement'] = (symbols[refine[0]], refine[1])
        try:
            vp.odbDisplay.setPrimaryVariable(**kwargs)
        except Exception as exc:
            fields = []
            try:
                fields = list(step.frames[idxs[-1]].fieldOutputs.keys())
            except Exception:
                pass
            info['available_fields'] = [str(k) for k in fields[:24]]
            raise ValueError(
                'Abaqus 无法在该 ODB 上显示 %s（%s）。最后帧可用场：%s。'
                % (label, str(exc), ', '.join(str(k) for k in fields[:12]) or '无')
            )

        # Keep the native Abaqus colour legend + triad; hide the long viewport
        # title/state blocks (the app adds a clean caption bar instead).
        try:
            vp.viewportAnnotationOptions.setValues(triad=ON, legend=ON, title=OFF, state=OFF)
        except Exception:
            pass
        session.pngOptions.setValues(imageSize=(W, H))

        step_index = step_names.index(step_name)
        info['view_fit'] = 'fitView + 0.88 zoom per exported frame'
        for seq, fi in enumerate(idxs):
            vp.odbDisplay.setFrame(step=step_index, frame=fi)
            # Keep every frame fully inside the viewport and leave room for
            # the native Abaqus legend on the left.
            try:
                vp.view.fitView()
                try:
                    vp.view.zoom(0.88)
                except Exception:
                    pass
            except Exception:
                pass
            png = os.path.join(OUTDIR, 'frame_%02d.png' % seq)
            session.printToFile(fileName=png, format=PNG, canvasObjects=(vp,))
            if not os.path.isfile(png) or os.path.getsize(png) < 200:
                raise RuntimeError('Abaqus 未写出第 %d 帧 PNG（frame index %d）' % (seq, fi))
            info['frames'].append(int(fi))
            try:
                info['times'].append(float(step.frames[fi].frameValue))
            except Exception:
                info['times'].append(0.0)
            info['pngs'].append(os.path.basename(png))

        info['ok'] = True
        info['step'] = step_name
        info['total_frames'] = int(n)
        info['available_frames'] = int(len(valid))
        info['elapsed_s'] = round(time.time() - t0, 2)
        try:
            odb.close()
        except Exception:
            pass
    except Exception as exc:
        info['error'] = str(exc)
        info['traceback'] = traceback.format_exc()
        info['elapsed_s'] = round(time.time() - t0, 2)
    write_manifest(info)


main()

