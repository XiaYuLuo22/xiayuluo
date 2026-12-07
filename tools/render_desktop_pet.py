"""Render the pinned Silly-cat Blender model for the Windows desktop pet."""
from hashlib import sha256
from pathlib import Path
import sys

import bpy
from mathutils import Vector

source = Path(bpy.data.filepath)
expected = 'e742efc374418d348ad502e40014be8da02b71f343416af314abd4aa62c6b4d9'
if sha256(source.read_bytes()).hexdigest() != expected:
    raise ValueError('Load the pinned Silly-cat source before rendering.')
output = Path(sys.argv[sys.argv.index('--') + 1])
stage = bpy.context.scene
stage.frame_set(20)


def set_material(material_name, colors, roughness):
    material = bpy.data.materials[material_name]
    nodes, links = material.node_tree.nodes, material.node_tree.links
    shader = nodes.new('ShaderNodeBsdfPrincipled')
    shader.inputs['Roughness'].default_value = roughness
    if isinstance(colors, dict):
        mix = nodes['Mix']
        for name, value in colors.items():
            color_socket = next(slot for slot in mix.inputs if slot.name == name and slot.type == 'RGBA')
            for link in list(color_socket.links):
                links.remove(link)
            color_socket.default_value = value
        color = nodes['Mix.001'].outputs['Result'] if material_name == 'cateye' else mix.outputs['Result']
        links.new(color, shader.inputs['Base Color'])
    else:
        shader.inputs['Base Color'].default_value = colors
    links.new(shader.outputs['BSDF'], nodes['Material Output'].inputs['Surface'])


set_material('catBody', {'A': (.93, .86, .81, 1), 'B': (.92, .9, .88, 1)}, .54)
set_material('catMouth', (.95, .78, .76, 1), .57)
set_material('cateye', {'A': (.30, .115, .065, 1), 'B': (.038, .022, .026, 1)}, .28)
set_material('black simple', (.24, .102, .14, 1), .55)

main = {'cat.001', 'cat.002', 'eyer', 'eyel', 'NurbsPath'}
for obj in stage.objects:
    if obj.name not in main:
        obj.hide_render = True

for eye_name in ('eyer', 'eyel'):
    eye = stage.objects[eye_name]
    eye.scale *= 1.32

# Place two matte blush spots on the forward surface of the original mesh.
bpy.context.view_layer.update()
coat = stage.objects['cat.001'].evaluated_get(bpy.context.evaluated_depsgraph_get())
blush = bpy.data.materials.new('Blush')
blush.use_nodes = True
shader = blush.node_tree.nodes['Principled BSDF']
shader.inputs['Base Color'].default_value = (.84, .29, .35, 1)
shader.inputs['Roughness'].default_value = .72
inverse = coat.matrix_world.inverted()
for side in (-1, 1):
    origin = inverse @ Vector((-6, side * .53, .24))
    direction = inverse.to_3x3() @ Vector((1, 0, 0))
    hit, point, normal, _ = coat.ray_cast(origin, direction)
    if not hit:
        raise RuntimeError('The original cat surface did not match the blush positions.')
    center = coat.matrix_world @ point
    outward = (inverse.transposed().to_3x3() @ normal).normalized()
    bpy.ops.mesh.primitive_uv_sphere_add(segments=32, ring_count=16, location=center - outward * .002)
    cheek = bpy.context.object
    cheek.scale = (.117, .066, .017)
    cheek.rotation_euler = outward.to_track_quat('Z', 'Y').to_euler()
    cheek.data.materials.append(blush)
    for polygon in cheek.data.polygons:
        polygon.use_smooth = True

bpy.ops.object.camera_add()
camera = bpy.context.object
stage.camera = camera
camera.data.type = 'ORTHO'
camera.data.ortho_scale = 4.75
target = Vector((.35, .04, .36))
camera.location = target + Vector((-9.1, -4.65, 2.15))
camera.rotation_euler = (target - camera.location).to_track_quat('-Z', 'Y').to_euler()


def area_light(name, location, energy, size, color):
    light = bpy.data.lights.new(name, 'AREA')
    light.energy = energy
    light.shape = 'DISK'
    light.size = size
    light.color = color
    obj = bpy.data.objects.new(name, light)
    stage.collection.objects.link(obj)
    obj.location = location
    obj.rotation_euler = (target - obj.location).to_track_quat('-Z', 'Y').to_euler()


area_light('Daylight', (-5, -4, 7), 850, 6, (1, .89, .82))
area_light('Fill', (-3, 6, 3), 420, 6, (.82, .87, 1))
area_light('Rim', (6, 1, 6), 760, 5, (1, .82, .83))
stage.world.use_nodes = True
stage.world.node_tree.nodes.get('Background').inputs['Color'].default_value = (.53, .51, .6, 1)
stage.world.node_tree.nodes.get('Background').inputs['Strength'].default_value = .35

stage.render.engine = 'CYCLES'
stage.cycles.samples = 192
stage.cycles.use_denoising = False
stage.render.threads_mode = 'FIXED'
stage.render.threads = 6
stage.render.resolution_x = stage.render.resolution_y = 600
stage.render.resolution_percentage = 100
stage.render.film_transparent = True
stage.render.image_settings.file_format = 'PNG'
stage.render.image_settings.color_mode = 'RGBA'
stage.view_settings.view_transform = 'AgX'
stage.render.filepath = str(output)
bpy.ops.render.render(write_still=True)
