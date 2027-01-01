# Run by convert3d inside headless Blender:
#   blender -b --factory-startup --python blender_convert.py -- job.json
# job.json: {"input", "output", "format", "search_dirs": [...], "unpack_dir"}
# With "format": "png" it renders a thumbnail of "size" pixels instead.

import gzip
import json
import math
import os
import re
import shutil
import struct
import sys

import bpy
import numpy as np
from mathutils import Color, Matrix, Vector

IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".tga", ".tif", ".tiff", ".bmp", ".exr", ".hdr", ".webp", ".dds", ".psd")
MAX_INDEXED_FILES = 50000
NOT_A_SPLAT = "only Gaussian splats (a splat .ply) can become .spz, and this file is an ordinary model"

# Gaussian splats (.spz, https://github.com/nianticlabs/spz). In between they are
# {property: values}, named and oriented (Y down, Z forward) as in a splat .ply.
# .ply <-> .spz skips the Blender scene, whose splat support varies by version.
SH_C0 = 0.28209479177387814
SPZ_COLOR_SCALE = 0.15
# SPZ is Y up, Z back: the signs each value takes when Y and Z flip.
FLIP_POS = (1, -1, -1)
FLIP_QUAT = (1, -1, -1, 1)
# The last sign follows the reference library; the math says 1, but files are made with it.
FLIP_SH = (-1, -1, 1, -1, 1, 1, -1, 1, -1, 1, -1, -1, 1, -1, 1, -1, 1, -1, 1, 1, -1, 1, -1, -1)
PLY_TYPES = {
    "char": "i1", "uchar": "u1", "short": "<i2", "ushort": "<u2", "int": "<i4", "uint": "<u4", "float": "<f4",
    "double": "<f8", "int8": "i1", "uint8": "u1", "int16": "<i2", "uint16": "<u2", "int32": "<i4", "uint32": "<u4",
    "float32": "<f4", "float64": "<f8",
}


def read_spz(path):
    with open(path, "rb") as f:
        data = f.read()
    packed = data[:2] == b"\x1f\x8b"
    if packed:
        data = gzip.decompress(data)
    if len(data) < 16 or data[:4] != b"NGSP":
        raise RuntimeError("not an .spz file")
    version, n, degree, frac_bits, flags = struct.unpack_from("<IIBBB", data, 4)
    if version not in ((2, 3) if packed else (4,)) or degree > 4:
        raise RuntimeError(f"unsupported .spz (version {version}, SH degree {degree})")
    if flags & 2:
        print("warning: .spz extensions are ignored")
    dim = (degree + 1) ** 2 - 1
    rot_size = 3 if version == 2 else 4
    sizes = [n * k for k in (9, 1, 3, 3, rot_size, dim * 3)]
    if packed:
        offset, streams = 16, []
        for size in sizes:
            streams.append(data[offset:offset + size])
            offset += size
    else:
        try:
            import zstandard
        except ImportError:
            raise RuntimeError("this Blender has no zstandard module, needed for version 4 .spz files")
        toc = struct.unpack_from("<I", data, 16)[0]
        offset, streams = toc + data[15] * 16, []
        for i in range(data[15]):
            size = struct.unpack_from("<Q", data, toc + i * 16)[0]
            streams.append(zstandard.ZstdDecompressor().decompressobj().decompress(data[offset:offset + size]))
            offset += size
        if not dim:
            streams.append(b"")
    if [len(s) for s in streams] != sizes:
        raise RuntimeError("the .spz file is damaged")
    pos, alpha, color, scale, rot, sh = (np.frombuffer(s, np.uint8) for s in streams)

    pos = pos.reshape(-1, 3, 3).astype(np.int32)
    pos = pos[..., 0] | pos[..., 1] << 8 | pos[..., 2] << 16
    pos = (pos - ((pos & 0x800000) << 1)) / (1 << frac_bits) * FLIP_POS
    quat = np.zeros((n, 4))
    if version == 2:
        quat[:, :3] = rot.reshape(-1, 3) / 127.5 - 1
        largest = np.full(n, 3)
    else:
        bits = rot.view("<u4")
        largest = bits >> 30
        for i in (3, 2, 1, 0):
            stored = largest != i
            value = (bits & 511) / 511 * math.sqrt(0.5) * np.where(bits & 512, -1, 1)
            quat[:, i] = np.where(stored, value, 0)
            bits = np.where(stored, bits >> 10, bits)
    quat[np.arange(n), largest] = np.sqrt(np.maximum(0, 1 - (quat ** 2).sum(1)))
    quat *= FLIP_QUAT

    # Fully clear or opaque would be infinite, so stay just inside the range.
    a = np.clip(alpha, 0.1, 254.9) / 255
    attrs = {"opacity": np.log(a / (1 - a))}
    for i in range(3):
        attrs["xyz"[i]] = pos[:, i]
        attrs[f"f_dc_{i}"] = (color[i::3] / 255 - 0.5) / SPZ_COLOR_SCALE
        attrs[f"scale_{i}"] = scale[i::3] / 16 - 10
    for i in range(4):
        attrs[f"rot_{i}"] = quat[:, (i + 3) % 4]
    for j in range(dim):
        for c in range(3):
            attrs[f"f_rest_{c * dim + j}"] = (sh[j * 3 + c::dim * 3] / 128 - 1) * FLIP_SH[j]
    return attrs


def write_splat_ply(path, attrs):
    dim = sum(name.startswith("f_rest_") for name in attrs)
    names = ["x", "y", "z", "nx", "ny", "nz"] + [f"f_dc_{i}" for i in range(3)] + [f"f_rest_{i}" for i in range(dim)]
    names += ["opacity"] + [f"scale_{i}" for i in range(3)] + [f"rot_{i}" for i in range(4)]
    table = np.zeros((len(attrs["x"]), len(names)), "<f4")
    for i, name in enumerate(names):
        if name in attrs:
            table[:, i] = attrs[name]
    header = ["ply", "format binary_little_endian 1.0", f"element vertex {len(table)}"]
    header += [f"property float {name}" for name in names] + ["end_header", ""]
    with open(path, "wb") as f:
        f.write("\n".join(header).encode())
        table.tofile(f)


def read_splat_ply(path):
    with open(path, "rb") as f:
        lines = []
        while not lines or lines[-1] != ["end_header"]:
            line = f.readline()
            if not line or len(lines) > 1000:
                raise RuntimeError("the .ply file is damaged")
            words = line.decode("latin-1").split()
            if words and words[0] not in ("comment", "obj_info"):
                lines.append(words)
        elements = [i for i, words in enumerate(lines) if words[0] == "element"]
        first = lines[elements[0]:(elements + [len(lines) - 1])[1]] if elements else [[""]]
        names = {words[-1] for words in first[1:]}
        needed = {"x", "y", "z", "opacity", "f_dc_0", "f_dc_1", "f_dc_2", "scale_0", "scale_1", "scale_2"}
        if not names >= needed | {f"rot_{i}" for i in range(4)}:
            raise RuntimeError(NOT_A_SPLAT)
        if lines[1][1] != "binary_little_endian":
            raise RuntimeError("only binary little-endian splat .ply files are supported")
        count = int(first[0][2])
        table = np.fromfile(f, np.dtype([(words[2], PLY_TYPES[words[1]]) for words in first[1:]]), count)
    if len(table) != count:
        raise RuntimeError("the .ply file is damaged")
    return {name: table[name].astype(np.float64) for name in names}


def import_spz(path, fmt):
    """A colored point cloud, standing upright."""
    if fmt == "stl":
        raise RuntimeError("Gaussian splats have no surface, so they cannot become .stl")
    attrs = read_spz(path)
    mesh = bpy.data.meshes.new("splat")
    mesh.vertices.add(len(attrs["x"]))
    mesh.vertices.foreach_set("co", np.stack([attrs["x"], attrs["z"], -attrs["y"]], 1).astype(np.float32).ravel())
    rgba = np.stack([attrs[f"f_dc_{i}"] * SH_C0 + 0.5 for i in range(3)] + [1 / (1 + np.exp(-attrs["opacity"]))], 1)
    colors = mesh.color_attributes.new("Color", "BYTE_COLOR", "POINT")
    colors.data.foreach_set("color_srgb", np.clip(rgba, 0, 1).astype(np.float32).ravel())
    mesh.update()
    bpy.context.scene.collection.objects.link(bpy.data.objects.new("splat", mesh))


def write_spz(path, attrs):
    """Writes version 3: every .spz reader takes it, and it needs only gzip."""
    n = len(attrs["x"])

    def columns(prefix, order):
        return np.stack([attrs[f"{prefix}_{i}"] for i in order], 1)

    def to_bytes(values):
        return np.clip(np.round(values), 0, 255).astype(np.uint8).tobytes()

    pos = np.stack([attrs["x"], attrs["y"], attrs["z"]], 1) * FLIP_POS
    # 24-bit fixed point: 12 fractional bits, or fewer when the scene is too big for that.
    frac_bits = 12
    while frac_bits and np.abs(pos).max(initial=0) * (1 << frac_bits) > 0x7FFFFF:
        frac_bits -= 1
    fixed = np.round(pos * (1 << frac_bits)).astype("<i4")

    quat = columns("rot", (1, 2, 3, 0)) * FLIP_QUAT
    quat /= np.maximum(np.linalg.norm(quat, axis=1, keepdims=True), 1e-12)
    largest = np.abs(quat).argmax(1)
    quat *= np.where(quat[np.arange(n), largest] < 0, -1, 1)[:, None]
    bits = largest.astype("<u4")
    for i in range(4):
        value = (np.abs(quat[:, i]) / math.sqrt(0.5) * 511 + 0.5).astype("<u4") | (quat[:, i] < 0).astype("<u4") << 9
        bits = np.where(largest != i, bits << 10 | value, bits)

    rest = 0
    while f"f_rest_{rest}" in attrs:
        rest += 1
    degree = max(d for d in range(5) if ((d + 1) ** 2 - 1) * 3 <= rest)
    dim = (degree + 1) ** 2 - 1
    sh = np.empty((n, dim, 3), np.uint8)
    for j in range(dim):
        step = 8 if j < 3 else 16  # 5 bits for degree 1, 4 above, as the reference encoder does
        for c in range(3):
            q = np.round(attrs[f"f_rest_{c * (rest // 3) + j}"] * FLIP_SH[j] * 128) + 128
            sh[:, j, c] = np.clip((q + step // 2) // step * step, 0, 255)

    with gzip.open(path, "wb", compresslevel=6) as f:
        f.write(struct.pack("<4sIIBBBB", b"NGSP", 3, n, degree, frac_bits, 0, 0))
        f.write(fixed.view(np.uint8).reshape(-1, 4)[:, :3].tobytes())
        f.write(to_bytes(255 / (1 + np.exp(-np.clip(attrs["opacity"], -50, 50)))))
        f.write(to_bytes((columns("f_dc", range(3)) * SPZ_COLOR_SCALE + 0.5) * 255))
        f.write(to_bytes((columns("scale", range(3)) + 10) * 16))
        f.write(bits.astype("<u4").tobytes())
        f.write(sh.tobytes())



def import_file(path, ext):
    if ext == ".blend":
        bpy.ops.wm.open_mainfile(filepath=path, load_ui=False)
        return
    bpy.ops.wm.read_homefile(use_empty=True)
    if ext == ".fbx":
        try:
            bpy.ops.wm.fbx_import(filepath=path)
        except (AttributeError, RuntimeError) as e:
            print(f"native FBX importer failed ({e}), trying the Python one")
            bpy.ops.import_scene.fbx(filepath=path, use_image_search=True)
    elif ext in (".glb", ".gltf"):
        bpy.ops.import_scene.gltf(filepath=path)
    elif ext == ".obj":
        bpy.ops.wm.obj_import(filepath=path)
    elif ext == ".abc":
        bpy.ops.wm.alembic_import(filepath=path, as_background_job=False)
    elif ext in (".usd", ".usda", ".usdc", ".usdz"):
        bpy.ops.wm.usd_import(filepath=path, import_textures_mode="IMPORT_PACK")
    elif ext == ".stl":
        bpy.ops.wm.stl_import(filepath=path)
    elif ext == ".ply":
        bpy.ops.wm.ply_import(filepath=path)
    elif ext == ".spz":
        import_spz(path, JOB["format"])
    else:
        raise RuntimeError(f"Blender cannot import {ext}")


def index_files(dirs):
    """Maps lower-case file names (and stems of images) to paths under dirs."""
    by_name, by_stem = {}, {}
    count = 0
    for root_dir in dirs:
        for root, subdirs, files in os.walk(root_dir):
            subdirs[:] = [d for d in subdirs if not d.startswith(".") and d != "__MACOSX"]
            for f in files:
                p = os.path.join(root, f)
                low = f.lower()
                by_name.setdefault(low, p)
                stem, ext = os.path.splitext(low)
                if ext in IMAGE_EXTS:
                    by_stem.setdefault(stem, p)
                count += 1
                if count > MAX_INDEXED_FILES:
                    return by_name, by_stem
    return by_name, by_stem


def relink_images(search_dirs):
    """Finds textures whose stored path is broken (e.g. C:\\Users\\artist\\...)."""
    broken = [
        img for img in bpy.data.images
        if img.source in {"FILE", "SEQUENCE", "TILED"}
        and not img.packed_file
        and img.filepath
        and not os.path.isfile(bpy.path.abspath(img.filepath))
    ]
    if not broken:
        return
    by_name, by_stem = index_files(search_dirs)
    for img in broken:
        name = re.split(r"[\\/]", img.filepath)[-1].lower()
        found = by_name.get(name) or by_stem.get(os.path.splitext(name)[0])
        if found:
            print(f"relinked texture {img.filepath} -> {found}")
            img.filepath = found
            img.reload()
        else:
            print(f"missing texture: {img.filepath}")


def unpack_images(unpack_dir):
    """Writes packed textures (from .blend/.usdz/.glb) to real files so every
    exporter can copy or embed them."""
    os.makedirs(unpack_dir, exist_ok=True)
    used = set()
    for img in bpy.data.images:
        if not img.packed_file or img.source != "FILE":
            continue
        name = bpy.path.clean_name(os.path.splitext(img.name)[0]) or "texture"
        ext = os.path.splitext(img.filepath)[1].lower() or "." + (img.file_format or "png").lower()
        if ext not in IMAGE_EXTS:
            ext = ".png"
        fname = name + ext
        i = 1
        while fname.lower() in used:
            i += 1
            fname = f"{name}_{i}{ext}"
        used.add(fname.lower())
        path = os.path.join(unpack_dir, fname)
        with open(path, "wb") as f:
            f.write(img.packed_file.data)
        img.filepath = path
        img.unpack(method="REMOVE")


def render_thumbnail(path, size):
    """Renders the visible geometry from a three-quarter view onto a
    transparent background."""
    scene = bpy.context.scene
    depsgraph = bpy.context.evaluated_depsgraph_get()
    corners = [
        obj.matrix_world @ Vector(c)
        for obj in scene.objects
        if obj.type in {"MESH", "CURVE", "SURFACE", "META", "FONT", "CURVES", "POINTCLOUD", "VOLUME"}
        and obj.visible_get()
        for c in obj.evaluated_get(depsgraph).bound_box
    ]
    if not corners:
        raise RuntimeError("nothing to render")
    lo = Vector(min(c[i] for c in corners) for i in range(3))
    hi = Vector(max(c[i] for c in corners) for i in range(3))
    center = (lo + hi) / 2
    radius = max((hi - lo).length / 2, 1e-4)

    cam_data = bpy.data.cameras.new("c3d_thumb")
    cam_data.angle = math.radians(35)
    cam = bpy.data.objects.new("c3d_thumb", cam_data)
    scene.collection.objects.link(cam)
    direction = Vector((1.0, -1.4, 0.8)).normalized()
    rotation = (-direction).to_track_quat("-Z", "Y")
    right, up = rotation @ Vector((1, 0, 0)), rotation @ Vector((0, 1, 0))
    # Back off just far enough for every corner to fit in the frame.
    tan_half = math.tan(cam_data.angle / 2) * 0.95
    dist = max(
        (c - center).dot(direction) + max(abs((c - center).dot(right)), abs((c - center).dot(up))) / tan_half
        for c in corners
    )
    dist = max(dist, radius * 0.1)
    cam.location = center + direction * dist
    cam.rotation_euler = rotation.to_euler()
    cam_data.clip_start = dist / 100
    cam_data.clip_end = dist + radius * 4
    scene.camera = cam

    r = scene.render
    r.resolution_x = r.resolution_y = size
    r.resolution_percentage = 100
    r.film_transparent = True
    r.image_settings.file_format = "PNG"
    r.image_settings.color_mode = "RGBA"
    r.filepath = path
    r.engine = "BLENDER_WORKBENCH"
    shading = scene.display.shading
    shading.light = "STUDIO"
    shading.color_type = "TEXTURE"
    shading.show_cavity = True
    scene.display.render_aa = "8"
    try:
        bpy.ops.render.render(write_still=True)
    except RuntimeError as e:
        # Workbench needs a GPU context; Cycles on the CPU works anywhere.
        print(f"workbench render failed ({e}), using Cycles")
        r.engine = "CYCLES"
        scene.cycles.device = "CPU"
        scene.cycles.samples = 16
        if scene.world is None:
            scene.world = bpy.data.worlds.new("c3d_thumb")
        scene.world.color = (0.8, 0.8, 0.8)
        bpy.ops.render.render(write_still=True)


def vrml_rows(values, fmt):
    """One text line per row of a 2D array."""
    return ("\n".join([fmt] * len(values)) % tuple(values.ravel().tolist())) if len(values) else ""


def vrml_indexed(values, digits):
    """The distinct rows, and each row's index among them."""
    unique, index = np.unique(np.round(values, digits), axis=0, return_inverse=True)
    return unique, index.reshape(-1)


def vrml_image(mat):
    """The image feeding Base Color, through any nodes in between."""
    shader = next((n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED"), None) if mat.node_tree else None
    todo = list(shader.inputs["Base Color"].links) if shader else []
    seen = set()
    while todo:
        node = todo.pop(0).from_node
        if node in seen:
            continue
        seen.add(node)
        if node.type == "TEX_IMAGE" and node.image:
            return node.image
        todo += [link for socket in node.inputs for link in socket.links]
    return None


def vrml_texture(image, folder, done):
    """Puts the image beside the .wrl as PNG or JPEG, all VRML requires readers to take."""
    if image.name in done:
        return done[image.name]
    src = bpy.path.abspath(image.filepath)
    ext = os.path.splitext(src)[1].lower()
    keep = ext in (".png", ".jpg", ".jpeg") and os.path.isfile(src)
    stem = re.sub(r"[^A-Za-z0-9_-]", "_", os.path.splitext(image.name)[0]) or "texture"
    name, i = stem, 1
    while name.lower() in {os.path.splitext(n)[0].lower() for n in done.values() if n}:
        i += 1
        name = f"{stem}_{i}"
    name += ext if keep else ".png"
    try:
        if keep:
            shutil.copyfile(src, os.path.join(folder, name))
        else:
            image.file_format = "PNG"
            image.save(filepath=os.path.join(folder, name))
    except (OSError, RuntimeError) as e:
        print(f"texture {image.name} skipped: {e}")
        name = None
    done[image.name] = name
    return name


def vrml_appearance(mat, folder, done):
    color, emission, rough, alpha, image = (0.8, 0.8, 0.8), (0, 0, 0), 0.5, 1, None
    if mat:
        color, rough = mat.diffuse_color[:3], mat.roughness
        tree = mat.node_tree
        shader = next((n for n in tree.nodes if n.type == "BSDF_PRINCIPLED"), None) if tree else None
        if shader:
            value = {s.name: s.default_value for s in shader.inputs if hasattr(s, "default_value")}
            color, rough, alpha = value["Base Color"][:3], value["Roughness"], value["Alpha"]
            strength = value.get("Emission Strength", 0)
            emission = [c * strength for c in value.get("Emission Color", (0, 0, 0))[:3]]
        image = vrml_image(mat)

    def rgb(linear):
        srgb = Color([min(max(c, 0), 1) for c in linear]).from_scene_linear_to_srgb()
        return "%.4g %.4g %.4g" % tuple(min(max(c, 0), 1) for c in srgb)

    text = f"appearance Appearance {{ material Material {{ diffuseColor {rgb(color)} emissiveColor {rgb(emission)}"
    text += " shininess %.4g transparency %.4g }" % (min(max(1 - rough, 0), 1), min(max(1 - alpha, 0), 1))
    name = vrml_texture(image, folder, done) if image else None
    if name:
        text += f' texture ImageTexture {{ url "{name}" }}'
    return text + " }", bool(name)


def vrml_shapes(obj, matrix, mesh, folder, done):
    def read(items, name, width, kind=np.float32):
        values = np.empty(len(items) * width, kind)
        items.foreach_get(name, values)
        return values.reshape(-1, width)

    # World space, turned from Blender's Z up to VRML's Y up.
    world = np.array(Matrix.Rotation(-math.pi / 2, 4, "X") @ matrix)
    linear = world[:3, :3]
    co = read(mesh.vertices, "co", 3) @ linear.T + world[:3, 3]

    colors, corner_colors = None, False
    attr = mesh.color_attributes.active_color
    if attr and len(attr.data):
        colors, corner_colors = np.clip(read(attr.data, "color_srgb", 4)[:, :3], 0, 1), attr.domain == "CORNER"

    if not len(mesh.polygons):
        if len(co) and not len(mesh.edges):
            yield "Shape { geometry PointSet { coord Coordinate { point [\n" + vrml_rows(co, "%.7g %.7g %.7g,") + "\n] }"
            if colors is not None:
                yield "color Color { color [\n" + vrml_rows(colors, "%.4g %.4g %.4g,") + "\n] }"
            yield "} }\n"
        return

    mesh.calc_loop_triangles()
    tris = mesh.loop_triangles
    verts, loops = read(tris, "vertices", 3, np.int32), read(tris, "loops", 3, np.int32)
    slots = read(tris, "material_index", 1, np.int32).ravel()
    normals = read(mesh.corner_normals, "vector", 3)
    if abs(np.linalg.det(linear)) > 1e-20:
        normals = normals @ np.linalg.inv(linear)
    normals /= np.maximum(np.linalg.norm(normals, axis=1, keepdims=True), 1e-12)
    if np.linalg.det(linear) < 0:  # mirrored: keep the front faces in front
        verts, loops = verts[:, ::-1], loops[:, ::-1]
    uv = read(mesh.uv_layers.active.data, "uv", 2) if mesh.uv_layers.active else None

    def indexed(field, node, key, values, index, digits, fmt):
        unique, index = vrml_indexed(values[index.ravel()], digits)
        out = f"{field} {node} {{ {key} [\n" + vrml_rows(unique, fmt) + f"\n] }}\n{field}Index [\n"
        return out + vrml_rows(index.reshape(-1, 3), "%d %d %d -1") + "\n]\n"

    for slot in np.unique(slots):
        mat = obj.material_slots[slot].material if slot < len(obj.material_slots) else None
        appearance, textured = vrml_appearance(mat, folder, done)
        part = slots == slot
        used, index = np.unique(verts[part], return_inverse=True)
        yield f"Shape {{ {appearance}\ngeometry IndexedFaceSet {{ solid FALSE\n"
        yield "coord Coordinate { point [\n" + vrml_rows(co[used], "%.7g %.7g %.7g,") + "\n] }\ncoordIndex [\n"
        yield vrml_rows(index.reshape(-1, 3), "%d %d %d -1") + "\n]\n"
        yield indexed("normal", "Normal", "vector", normals, loops[part], 4, "%.4g %.4g %.4g,")
        if textured and uv is not None:
            yield indexed("texCoord", "TextureCoordinate", "point", uv, loops[part], 6, "%.6g %.6g,")
        elif colors is not None and mat is None:
            corners = loops[part] if corner_colors else verts[part]
            yield indexed("color", "Color", "color", colors, corners, 4, "%.4g %.4g %.4g,")
        yield "} }\n"


def export_wrl(path):
    """VRML 2.0 (VRML97), with world transforms baked into the points."""
    done, shapes = {}, 0
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("#VRML V2.0 utf8\n")
        for inst in bpy.context.evaluated_depsgraph_get().object_instances:
            obj = inst.object
            if obj.type not in {"MESH", "CURVE", "SURFACE", "META", "FONT"} or not inst.show_self:
                continue
            mesh = obj.to_mesh()
            if mesh:
                for text in vrml_shapes(obj, inst.matrix_world, mesh, os.path.dirname(path), done):
                    f.write(text)
                    shapes += 1
            obj.to_mesh_clear()
    if not shapes:
        os.remove(path)
        raise RuntimeError("the file has no geometry to write")


def export_file(path, fmt):
    if fmt == "png":
        render_thumbnail(path, int(JOB.get("size", 256)))
        return
    if fmt == "blend":
        bpy.ops.file.pack_all()
        bpy.ops.wm.save_as_mainfile(filepath=path, copy=True, compress=True)
        return
    unpack_images(JOB["unpack_dir"])
    points = JOB["input"].lower().endswith(".spz")
    if fmt == "fbx":
        bpy.ops.export_scene.fbx(filepath=path, path_mode="COPY", embed_textures=True, add_leaf_bones=False)
    elif fmt == "glb":
        bpy.ops.export_scene.gltf(filepath=path, export_format="GLB", use_mesh_vertices=points)
    elif fmt == "gltf":
        bpy.ops.export_scene.gltf(filepath=path, export_format="GLTF_SEPARATE", use_mesh_vertices=points)
    elif fmt == "obj":
        bpy.ops.wm.obj_export(filepath=path, path_mode="COPY", export_materials=True, export_pbr_extensions=True)
    elif fmt == "abc":
        bpy.ops.wm.alembic_export(filepath=path, as_background_job=False)
    elif fmt in ("usd", "usda", "usdc", "usdz"):
        bpy.ops.wm.usd_export(
            filepath=path,
            export_materials=True,
            generate_preview_surface=True,
            export_textures_mode="NEW",
            relative_paths=True,
        )
    elif fmt == "stl":
        bpy.ops.wm.stl_export(filepath=path)
    elif fmt == "ply":
        bpy.ops.wm.ply_export(filepath=path)
    elif fmt == "wrl":
        export_wrl(path)
    else:
        raise RuntimeError(f"Blender cannot export .{fmt}")


argv = sys.argv[sys.argv.index("--") + 1:]
with open(argv[0], encoding="utf-8") as f:
    JOB = json.load(f)

src = JOB["input"]
src_ext = os.path.splitext(src)[1].lower()
if JOB["format"] == "spz":
    if src_ext not in (".ply", ".spz"):
        raise RuntimeError(NOT_A_SPLAT)
    write_spz(JOB["output"], read_spz(src) if src_ext == ".spz" else read_splat_ply(src))
elif src_ext == ".spz" and JOB["format"] == "ply":
    write_splat_ply(JOB["output"], read_spz(src))
else:
    import_file(src, src_ext)
    relink_images(list(dict.fromkeys([os.path.dirname(src)] + JOB["search_dirs"])))
    export_file(JOB["output"], JOB["format"])
print("convert3d: done")
