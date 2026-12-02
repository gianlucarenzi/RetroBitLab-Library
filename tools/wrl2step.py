# FreeCAD (GUI under xvfb-run, for the colours): a KiCad 5 VRML model (.wrl) as a STEP file with the same axes
# and origin, for kicad2step, which takes the .step that sits next to the .wrl of a footprint (without it
# the part is missing from the STEP of the board).
#
#   WRL_IN=RetroBitLab.3dshapes/X.wrl WRL_OUT=RetroBitLab.3dshapes/X.step \
#       xvfb-run -a freecad tools/wrl2step.py
#
# Environment: WRL_IN, WRL_OUT (absolute or relative to the working directory), WRL_SCALE (mm per VRML unit,
# default 2.54: KiCad 5 reads a .wrl in units of 0.1 inch, with the footprint's scale 1 1 1; use 1 for a
# model that the footprint scales by 0.3937).
# Every IndexedFaceSet becomes a shell of its triangles, sewn into a solid when it is closed; the parts keep the
# colour (diffuseColor) of their material. The result is faceted (no curved surfaces): it serves the 3D view,
# the STEP of the board and the clearance checks, not mechanical detail. Only the standard library and FreeCAD.
import math
import os
import re
import sys

import FreeCAD as App
import FreeCADGui as Gui
import ImportGui
import Part

V = App.Vector
env = os.environ.get
SRC = os.path.abspath(env("WRL_IN"))
DST = os.path.abspath(env("WRL_OUT"))
SCALE = float(env("WRL_SCALE", "2.54"))

TOKEN = re.compile(r'"[^"]*"|[{}\[\]]|[^\s,{}\[\]"#]+|#[^\n]*')
NUM = re.compile(r"^[-+]?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?$")


class Parser:
    def __init__(self, text):
        self.toks = [t for t in TOKEN.findall(text) if not t.startswith("#")]
        self.i = 0
        self.defs = {}

    def peek(self):
        return self.toks[self.i] if self.i < len(self.toks) else None

    def next(self):
        t = self.toks[self.i]
        self.i += 1
        return t

    def node(self):
        t = self.next()
        if t == "USE":
            return self.defs.get(self.next())
        name = None
        if t == "DEF":
            name = self.next()
            t = self.next()
        if t == "NULL":
            return None
        n = {"type": t, "f": {}}
        if name:
            self.defs[name] = n
        assert self.next() == "{", "expected { after " + t
        while self.peek() != "}":
            field = self.next()
            n["f"][field] = self.value()
        self.next()
        return n

    def value(self):
        t = self.peek()
        if t == "[":
            self.next()
            if self.peek() == "]":
                self.next()
                return []
            if NUM.match(self.peek()):
                vals = []
                while self.peek() != "]":
                    vals.append(float(self.next()))
                self.next()
                return vals
            items = []
            while self.peek() != "]":
                items.append(self.node())
            self.next()
            return items
        if NUM.match(t):
            vals = []
            while self.peek() is not None and NUM.match(self.peek()):
                vals.append(float(self.next()))
            return vals
        if t in ("TRUE", "FALSE") or t.startswith('"'):
            return self.next()
        return self.node()


def matrix(n):
    """Transform node -> App.Matrix (translation * center * rotation * scale * -center)"""
    f = n["f"]
    t = f.get("translation", [0, 0, 0])
    c = f.get("center", [0, 0, 0])
    r = f.get("rotation", [0, 0, 1, 0])
    s = f.get("scale", [1, 1, 1])
    m = App.Matrix()
    m.move(V(*t))
    m.move(V(*c))
    ax = V(*r[:3])
    if ax.Length > 1e-9 and abs(r[3]) > 1e-12:
        m = m.multiply(App.Rotation(ax, math.degrees(r[3])).toMatrix())
    sm = App.Matrix()
    sm.scale(s[0], s[1], s[2])
    m = m.multiply(sm)
    back = App.Matrix()
    back.move(V(-c[0], -c[1], -c[2]))
    return m.multiply(back)


groups = {}                        # material key -> [faces]


def add_shape(n, m):
    g = n["f"].get("geometry")
    if not g or g["type"] != "IndexedFaceSet" or not g["f"].get("coord"):
        return
    mat = ((n["f"].get("appearance") or {"f": {}})["f"].get("material") or {"f": {}})["f"]
    key = tuple(round(x, 3) for x in mat.get("diffuseColor", [0.8, 0.8, 0.8]))
    p = g["f"]["coord"]["f"]["point"]
    verts = [m.multiply(V(*p[i:i + 3])) for i in range(0, len(p) - 2, 3)]
    verts = [V(v.x * SCALE, v.y * SCALE, v.z * SCALE) for v in verts]
    cur, faces = [], []
    for k in list(g["f"].get("coordIndex", [])) + [-1]:
        k = int(k)
        if k >= 0:
            cur.append(k)
            continue
        for a in range(1, len(cur) - 1):             # fan: quads and polygons into triangles
            tri = [verts[cur[0]], verts[cur[a]], verts[cur[a + 1]]]
            if (tri[1] - tri[0]).cross(tri[2] - tri[0]).Length > 1e-9:
                faces.append(Part.Face(Part.makePolygon(tri + [tri[0]])))
        cur = []
    groups.setdefault(key, []).append(faces)


def walk(n, m):
    if n is None:
        return
    if n["type"] == "Transform":
        m = m.multiply(matrix(n))
    if n["type"] in ("Transform", "Group", "Collision", "Anchor", "Billboard"):
        ch = n["f"].get("children", [])
        for c in (ch if isinstance(ch, list) else [ch]):
            walk(c, m)
    elif n["type"] == "Shape":
        add_shape(n, m)


def main():
    global doc
    p = Parser(open(SRC, encoding="utf-8", errors="replace").read())
    while p.peek() is not None:
        walk(p.node(), App.Matrix())

    doc = App.newDocument("wrl2step")
    objs, solids, shells = [], 0, 0
    for key, lists in sorted(groups.items()):
        shapes = []
        for faces in lists:
            if not faces:
                continue
            sh = Part.makeShell(faces)
            try:
                sh.sewShape()
            except Exception:
                pass
            shape = sh
            try:
                if sh.isClosed():
                    so = Part.Solid(sh)
                    if so.Volume < 0:
                        so.reverse()
                    shape = so
                    solids += 1
                else:
                    shells += 1
            except Exception:
                shells += 1
            shapes.append(shape)
        if not shapes:
            continue
        o = doc.addObject("Part::Feature", "m%02x%02x%02x" % tuple(int(round(c * 255)) for c in key))
        o.Shape = Part.makeCompound(shapes)
        o.ViewObject.ShapeColor = tuple(key)
        objs.append(o)
    doc.recompute()
    bb = Part.makeCompound([o.Shape for o in objs]).BoundBox
    os.makedirs(os.path.dirname(DST), exist_ok=True)
    ImportGui.export(objs, DST)
    print("WRL2STEP %s: %d colour group(s), %d solid(s), %d open shell(s); mm: x %.2f..%.2f, y %.2f..%.2f, z %.2f..%.2f -> %s" % (
        os.path.basename(SRC), len(objs), solids, shells, bb.XMin, bb.XMax, bb.YMin, bb.YMax, bb.ZMin, bb.ZMax, DST))
    sys.stdout.flush()


try:
    main()
    code = 0
except Exception:
    import traceback
    traceback.print_exc()
    code = 1
sys.stdout.flush()
sys.stderr.flush()
os._exit(code)
