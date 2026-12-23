"""Authors the surface master material and its material functions.

Covers props, environment pieces and buildings. Terrain has its own master; see
author_landscape.py.

Run from the editor's Python console:

    import sys, importlib
    sys.path.append('<PluginDir>/Python')
    import author_surface as asm
    importlib.reload(asm)
    asm.build_all()

Every phase is idempotent: an existing asset is emptied and rebuilt in place so material
instances keep their references.

The heavy maths lives in Shaders/Public/MobSurface.ush and is reached from Custom nodes through
the /MobMaterials mapping the module registers, so the graphs here stay thin. Feature gating
is done with static bools inside the functions rather than switches in the master: a discarded
material function input is never compiled, so a layer that is switched off takes its texture
samples and its grade with it.
"""

import sys

import unreal

import mob_hooks
import mob_version

MEL = unreal.MaterialEditingLibrary
EAL = unreal.EditorAssetLibrary

ROOT = '/MobMaterials/Surface'

# Base name for the authored assets: M_<MASTER_NAME>, MI_<MASTER_NAME>_<Preset>. A recipe overrides it.
MASTER_NAME = 'MobSurface'
FN_ROOT = ROOT + '/Functions'

INCLUDES = ['/MobMaterials/Public/MobSurface.ush']

# The pack is BaseColor + Normal + CRM (Cavity, Roughness, Metallic). Placeholders have to match
# the sampler type they stand in for or the material will not compile.
BASE_TEX_BC = '/MobMaterials/Textures/T_BaseGrey'
BASE_TEX_NRM = '/MobMaterials/Textures/T_BaseNormal'
BASE_TEX_CRM = '/MobMaterials/Textures/T_BaseCRM'
BASE_TEX_NOISE = '/MobMaterials/Textures/T_BaseLinear'
BASE_TEX_EMISSIVE = '/MobMaterials/Textures/T_BaseBlack'
BASE_TEX_DETAIL = '/MobMaterials/Textures/T_BaseNormal'
# The opacity mask is read from alpha rather than a colour channel: alpha skips the sRGB decode, so
# the threshold an artist sets is the threshold the clip uses, and a masked prop can point this
# straight at its own BaseColor. The placeholder compresses without alpha, which samples as 1, so an
# instance that never assigns a mask clips nothing.
BASE_TEX_MASK = '/MobMaterials/Textures/T_BaseWhite'

WEATHER_MPC = '/MobMaterials/MPC_MobWeather'
WEATHER_PARAM = 'Wetness'
SNOW_PARAM = 'Snow'

# How far round the sky is turned. Written by whatever owns the sky sphere - MobWorld does, when a
# project has it - so a surface and a character reflect the same sky facing the same way.
SKY_YAW_PARAM = 'SkyYaw'

# The scene's wind, for foliage: direction times strength in XY (length 1 is an ordinary breeze), how
# far its gusts have travelled in Z (cm), and in W how fast they travel while nothing advances Z.
WIND_PARAM = 'Wind'
WIND_DEFAULT = (1.0, 0.0, 0.0, 555.0)

# Written by AMobTrampleVolume at runtime, which is what lets one render target be read without a
# dynamic material instance anywhere in the chain. The landscape builder authors the collection.
TRAMPLE_MPC = '/MobMaterials/MPC_MobTrample'
TRAMPLE_CENTRE_PARAM = 'TrampleCentre'
TRAMPLE_EXTENT_PARAM = 'TrampleExtent'
INCLUDE_TRAMPLE = True

# Written by UMobRustleSubsystem at runtime, one pair of vectors per disturber. A fixed count, because
# a collection has no arrays; four covers a duel and the people watching it.
RUSTLE_MPC = '/MobMaterials/MPC_MobRustle'
RUSTLE_SLOTS = 4
RUSTLE_SPHERE_PARAM = 'Rustle%dSphere'
RUSTLE_PUSH_PARAM = 'Rustle%dPush'
RUSTLE_TAIL_PARAM = 'Rustle%dTail'
SEEN_PARAM = 'Seen'
INCLUDE_RUSTLE = True

# Set by mob_recipe so a newly created collection can be written back onto the recipe.
RECIPE = None

# Recipe options. A feature left out here is not in the master at all, rather than present and
# switched off, so it costs no parameters and no graph.
INCLUDE_DETAIL = True
INCLUDE_TILE_BREAK = True
INCLUDE_PARALLAX = False
INCLUDE_PRIMITIVE_DATA = True
INCLUDE_DEBUG = True

# Foliage and glass are whole different masters, not switches: see build_master_material. Foliage
# wins if a recipe asks for both.
FOLIAGE = False
GLASS = False
INCLUDE_ACCUMULATION = True
INCLUDE_RIPPLES = True

LAYERS = ['Layer0', 'Layer1', 'Layer2']

FIT = unreal.FunctionInputType
CMOT = unreal.CustomMaterialOutputType
ST = unreal.MaterialSamplerType
MP = unreal.MaterialProperty


# ---------------------------------------------------------------------------
# Asset plumbing
# ---------------------------------------------------------------------------

def _tools():
    return unreal.AssetToolsHelpers.get_asset_tools()


def _log(msg):
    unreal.log('[MobMaterials] ' + str(msg))


def _clear_function(fn):
    """Empties a MaterialFunction.

    delete_all_material_expressions_in_function leaves nodes behind, so re-running a builder
    silently accumulates duplicate function inputs and the caller's connections then land on
    whichever copy the name lookup hits first. Loop until the graph is actually empty.
    """
    for _ in range(16):
        exprs = MEL.get_material_function_expressions(fn)
        if not exprs:
            return
        for e in exprs:
            MEL.delete_material_expression_in_function(fn, e)
    raise RuntimeError('could not empty material function %s' % fn.get_name())


def _clear_material(mat):
    """Empties a Material. Same caveat as _clear_function."""
    for _ in range(16):
        exprs = MEL.get_material_expressions(mat)
        if not exprs:
            return
        for e in exprs:
            MEL.delete_material_expression(mat, e)
    raise RuntimeError('could not empty material %s' % mat.get_name())


def get_or_create_function(name, description=''):
    path = FN_ROOT + '/' + name
    if EAL.does_asset_exist(path):
        fn = unreal.load_asset(path)
        _clear_function(fn)
    else:
        fn = _tools().create_asset(name, FN_ROOT, unreal.MaterialFunction,
                                   unreal.MaterialFunctionFactoryNew())
    fn.set_editor_property('description', description)
    fn.set_editor_property('expose_to_library', True)
    fn.set_editor_property('library_categories_text', ['MobMaterials', 'Surface'])
    return fn


def get_or_create_material(package_path, name):
    path = package_path + '/' + name
    if EAL.does_asset_exist(path):
        mat = unreal.load_asset(path)
        _clear_material(mat)
    else:
        mat = _tools().create_asset(name, package_path, unreal.Material,
                                    unreal.MaterialFactoryNew())
    return mat


def save(asset):
    mob_version.stamp(asset)
    EAL.save_loaded_asset(asset, only_if_is_dirty=False)


# ---------------------------------------------------------------------------
# Expression helpers
# ---------------------------------------------------------------------------

# Node positions below are authored on a loose grid for readability in the script. Material nodes
# are far wider than they are tall - a function call with twenty pins, a parameter with a long name
# - so authored columns can sit closer together than the nodes in them actually are. Rather than
# guess a scale, the graph is relaid out once it is built: distinct x positions become evenly
# spaced columns, which keeps the left-to-right order and guarantees nothing overlaps.
COLUMN_PITCH = 460


def _expr(mat, cls, x, y):
    return MEL.create_material_expression(mat, cls, int(x), y)


def _fnexpr(fn, cls, x, y):
    return MEL.create_material_expression_in_function(fn, cls, int(x), y)


def _spread(exprs):
    columns = sorted({e.get_editor_property('material_expression_editor_x') for e in exprs})
    # Left of the origin: the material's own output node sits at zero and cannot be moved, so
    # numbering columns from zero upwards puts the whole graph to the right of what it feeds.
    count = len(columns)
    placement = {x: (i - count) * COLUMN_PITCH for i, x in enumerate(columns)}
    for e in exprs:
        e.set_editor_property('material_expression_editor_x',
                              placement[e.get_editor_property('material_expression_editor_x')])


def _finish_fn(fn):
    """Lays the graph out, then commits it."""
    _spread(MEL.get_material_function_expressions(fn))
    MEL.update_material_function(fn)


def link(src, src_out, dst, dst_in):
    if not MEL.connect_material_expressions(src, src_out, dst, dst_in):
        raise RuntimeError('failed to connect %s.%s -> %s.%s'
                           % (src.get_name(), src_out, dst.get_name(), dst_in))


def _vec4(x, y, z, w):
    """PreviewValue is an FVector4f, whose Python binding takes no constructor arguments."""
    v = unreal.Vector4f()
    v.set_editor_property('x', float(x))
    v.set_editor_property('y', float(y))
    v.set_editor_property('z', float(z))
    v.set_editor_property('w', float(w))
    return v


def fn_input(fn, name, input_type, x, y, sort, default=None, description=''):
    e = _fnexpr(fn, unreal.MaterialExpressionFunctionInput, x, y)
    e.set_editor_property('input_name', name)
    e.set_editor_property('input_type', input_type)
    e.set_editor_property('sort_priority', sort)
    e.set_editor_property('description', description)
    if default is not None:
        if isinstance(default, (int, float)):
            default = (float(default), 0.0, 0.0, 0.0)
        while len(default) < 4:
            default = tuple(default) + (0.0,)
        e.set_editor_property('preview_value', _vec4(*default[:4]))
        e.set_editor_property('use_preview_value_as_default', True)
    return e


def fn_output(fn, name, x, y, sort):
    e = _fnexpr(fn, unreal.MaterialExpressionFunctionOutput, x, y)
    e.set_editor_property('output_name', name)
    e.set_editor_property('sort_priority', sort)
    return e


def custom(owner, code, output_type, input_names, extra_outputs, x, y, description):
    """Creates a Custom node inside a MaterialFunction (owner) or Material."""
    if isinstance(owner, unreal.MaterialFunction):
        e = _fnexpr(owner, unreal.MaterialExpressionCustom, x, y)
    else:
        e = _expr(owner, unreal.MaterialExpressionCustom, x, y)
    e.set_editor_property('code', code)
    e.set_editor_property('output_type', output_type)
    e.set_editor_property('description', description)
    # FCustomInput/FCustomOutput are plain USTRUCTs, so they take no constructor kwargs.
    ins = []
    for n in input_names:
        s = unreal.CustomInput()
        s.set_editor_property('input_name', n)
        ins.append(s)
    outs = []
    for n, t in extra_outputs:
        s = unreal.CustomOutput()
        s.set_editor_property('output_name', n)
        s.set_editor_property('output_type', t)
        outs.append(s)
    e.set_editor_property('inputs', ins)
    e.set_editor_property('additional_outputs', outs)
    e.set_editor_property('include_file_paths', INCLUDES)
    return e


def _fn_const(fn, value, x, y):
    e = _fnexpr(fn, unreal.MaterialExpressionConstant, x, y)
    e.set_editor_property('r', float(value))
    return e


def _fn_const3(fn, rgb, x, y):
    e = _fnexpr(fn, unreal.MaterialExpressionConstant3Vector, x, y)
    e.set_editor_property('constant', unreal.LinearColor(rgb[0], rgb[1], rgb[2], 1.0))
    return e


def _fn_switch(fn, value_expr, true_src, true_out, false_src, false_out, x, y):
    sw = _fnexpr(fn, unreal.MaterialExpressionStaticSwitch, x, y)
    link(true_src, true_out, sw, 'True')
    link(false_src, false_out, sw, 'False')
    link(value_expr, '', sw, 'Value')
    return sw


def _fn_sample(fn, tex_input, sampler_type, uv_src, uv_out, x, y):
    """One TextureSample on the shared wrap sampler.

    Shared:Wrap collapses every sample in the material onto one sampler state, which is what keeps
    a three layer triplanar material inside the 16 sampler limit at ES3.1. Derivatives are
    implicit: unlike the landscape's hex cells, these coordinates are continuous across the
    surface, so there is nothing for explicit gradients to fix.
    """
    s = _fnexpr(fn, unreal.MaterialExpressionTextureSample, x, y)
    s.set_editor_property('sampler_source', unreal.SamplerSourceMode.SSM_WRAP_WORLD_GROUP_SETTINGS)
    s.set_editor_property('sampler_type', sampler_type)
    s.set_editor_property('automatic_view_mip_bias', False)
    link(tex_input, '', s, 'Tex')
    link(uv_src, uv_out, s, 'UVs')
    return s


# ---------------------------------------------------------------------------
# MF_MobSurfaceLayer
# ---------------------------------------------------------------------------

_CODE_LAYER_UV = """
return MobPrepMeshUV(UV, UVScale, UVRotation, float2(UVOffsetU, UVOffsetV));
"""

# Kept apart from the mesh UV so a layer that is not triplanar prunes this node with its taps. A
# Custom node emits its whole body whether or not an output is read, so folding both into one
# would leave the projection maths running on every layer that never uses it.
_CODE_LAYER_TRIPLANAR = """
float2 UVX, UVY, UVZ;
MobTriplanarCoords(WorldPos, TriplanarScale, float2(UVOffsetU, UVOffsetV), UVX, UVY, UVZ);
OutUVY = UVY;
OutUVZ = UVZ;
Weights = MobTriplanarWeights(WorldNormal, TriplanarSharpness);
return UVX;
"""

# A second tiling of the same texture, at a scale and rotation incommensurate with the first so the
# two repeats never line up.
_CODE_LAYER_UV2 = """
return MobPrepMeshUV(UV, UVScale * TileBreakScale, UVRotation + 37.0f,
                     float2(UVOffsetU, UVOffsetV) + 0.37f);
"""

_CODE_VIEW_TANGENT = """
return MobWorldToTangent(CameraVector, Parameters.TangentToWorld);
"""

_CODE_PARALLAX_CHEAP = """
return MobParallaxOffset(UV, ViewTangent, Height, Amount);
"""

# The one place a Custom node samples a texture itself: a raymarch cannot be expressed as graph
# taps. It brings its own sampler with it, so this is also the one thing here that spends a
# sampler slot.
_CODE_PARALLAX_POM = """
return MobParallaxOcclusion(HeightTex, HeightTexSampler, UV, ViewTangent, Amount, (int)Steps, 0.0f);
"""

_CODE_TILEBREAK = """
return MobTileBreak(Base, Second,
    MobTileBreakAmount(PixelDepth, TileBreakStart, TileBreakFalloff, TileBreakAmount));
"""

_CODE_TILEBREAK_NORMAL = """
return MobTileBreakNormal(Base, Second,
    MobTileBreakAmount(PixelDepth, TileBreakStart, TileBreakFalloff, TileBreakAmount));
"""

_CODE_TRI_COMBINE = """
return MobTriplanarCombine(X, Y, Z, Weights);
"""

_CODE_TRI_NORMAL = """
float3 WorldN = MobTriplanarNormalCombine(NX, NY, NZ, GeoNormal, Weights);
return MobWorldToTangent(WorldN, Parameters.TangentToWorld);
"""

_CODE_LAYER_GRADE = """
float3 Col = MobContrast(MobApplyHSV(BC.rgb, HueShift, Saturation, Value), Contrast, 0.5f) * Tint;

OutNormal = MobAdjustNormal(NRM.rgb, NormalIntensity, NormalFlipY);
OutRoughness = saturate(MobRemap(CRM.g, RoughnessMin, RoughnessMax));

// Blue is metallic to a standard master and transmission to a foliage one. Both are read here and
// only one is connected, so the other is dead by the time the shader compiler is done with it.
OutMetallic = saturate(CRM.b * MetallicScale);
OutTransmission = saturate(CRM.b * TransmissionScale);

OutCavity = MobShapeCavity(CRM.r, CavityContrast);

// Height for the layer blend is the raw cavity, not the shaded one: contrast is a look control
// and the blend wants the surface as the sculpt left it.
OutHeight = saturate(CRM.r + HeightBias);

OutAlpha = BC.a;

return max(Col, 0.0f);
"""

# name, type, default, sort, description
_LAYER_CONTROLS = [
    ('UVScale', FIT.FUNCTION_INPUT_SCALAR, 1.0, 10, 'Mesh UV tiling'),
    ('UVRotation', FIT.FUNCTION_INPUT_SCALAR, 0.0, 11, 'Degrees'),
    ('UVOffsetU', FIT.FUNCTION_INPUT_SCALAR, 0.0, 12, ''),
    ('UVOffsetV', FIT.FUNCTION_INPUT_SCALAR, 0.0, 13, ''),
    ('TriplanarScale', FIT.FUNCTION_INPUT_SCALAR, 0.01, 14, 'World units to UV, used when bTriplanar is on'),
    ('TriplanarSharpness', FIT.FUNCTION_INPUT_SCALAR, 4.0, 15, 'How narrowly the three projections cross-fade'),
    ('TileBreakScale', FIT.FUNCTION_INPUT_SCALAR, 0.37, 16, 'Second tiling, relative to the first'),
    ('TileBreakStart', FIT.FUNCTION_INPUT_SCALAR, 1500.0, 17, 'Where the second tiling starts coming in'),
    ('TileBreakFalloff', FIT.FUNCTION_INPUT_SCALAR, 4000.0, 18, ''),
    ('TileBreakAmount', FIT.FUNCTION_INPUT_SCALAR, 0.7, 19, ''),
    ('ParallaxAmount', FIT.FUNCTION_INPUT_SCALAR, 0.04, 25, 'Depth in UV units. Small: 0.02 to 0.06'),
    ('ParallaxSteps', FIT.FUNCTION_INPUT_SCALAR, 16.0, 26, 'Raymarch steps, occlusion mode only'),
    ('NormalIntensity', FIT.FUNCTION_INPUT_SCALAR, 1.0, 20, ''),
    ('NormalFlipY', FIT.FUNCTION_INPUT_SCALAR, 0.0, 21, '1 for a DirectX-convention normal map'),
    ('RoughnessMin', FIT.FUNCTION_INPUT_SCALAR, 0.0, 30, ''),
    ('RoughnessMax', FIT.FUNCTION_INPUT_SCALAR, 1.0, 31, ''),
    ('MetallicScale', FIT.FUNCTION_INPUT_SCALAR, 1.0, 32, ''),
    ('TransmissionScale', FIT.FUNCTION_INPUT_SCALAR, 1.0, 33,
     'Foliage only: how much of the blue channel reaches the subsurface colour'),
    ('CavityContrast', FIT.FUNCTION_INPUT_SCALAR, 1.0, 34, ''),
    ('HeightBias', FIT.FUNCTION_INPUT_SCALAR, 0.0, 35, 'Pushes this layer up or down the blend'),
    ('HueShift', FIT.FUNCTION_INPUT_SCALAR, 0.0, 40, 'Degrees'),
    ('Saturation', FIT.FUNCTION_INPUT_SCALAR, 1.0, 41, ''),
    ('Value', FIT.FUNCTION_INPUT_SCALAR, 1.0, 42, ''),
    ('Contrast', FIT.FUNCTION_INPUT_SCALAR, 1.0, 43, ''),
]

_LAYER_OUTPUTS = ['BaseColor', 'Normal', 'Roughness', 'Metallic', 'Transmission', 'Cavity', 'Height',
                  'Alpha']

# The Custom node output each layer attribute leaves on, in _LAYER_OUTPUTS order.
_LAYER_OUTPUT_PINS = [''] + ['Out' + attr for attr in _LAYER_OUTPUTS[1:]]


def build_layer_function():
    """MF_MobSurfaceLayer: one layer, sampled and graded.

    Projection is chosen by the bTriplanar static bool. Triplanar costs three taps per texture
    instead of one, so it is off by default and belongs on rock and terrain-adjacent geometry
    rather than on anything that is already unwrapped.
    """
    fn = get_or_create_function(
        'MF_MobSurfaceLayer',
        'Samples and grades one surface layer from a BaseColor + Normal + CRM pack. Projection '
        'is chosen by the bTriplanar static bool; '
        'everything else is a scalar the master feeds from uniquely named parameters. Alpha is '
        'the base colour alpha, for emissive.')

    ins = {}
    ins['BC'] = fn_input(fn, 'BC', FIT.FUNCTION_INPUT_TEXTURE2D, -1600, -600, 0,
                         description='Base colour')
    ins['NRM'] = fn_input(fn, 'NRM', FIT.FUNCTION_INPUT_TEXTURE2D, -1600, -520, 1,
                          description='Tangent normal map')
    ins['CRM'] = fn_input(fn, 'CRM', FIT.FUNCTION_INPUT_TEXTURE2D, -1600, -440, 2,
                          description='R cavity, G roughness, B metallic or transmission')
    ins['UV'] = fn_input(fn, 'UV', FIT.FUNCTION_INPUT_VECTOR2, -1600, -360, 3,
                         default=(0.0, 0.0), description='Mesh UV0')
    ins['WorldPos'] = fn_input(fn, 'WorldPos', FIT.FUNCTION_INPUT_VECTOR3, -1600, -300, 4,
                               default=(0.0, 0.0, 0.0))
    ins['WorldNormal'] = fn_input(fn, 'WorldNormal', FIT.FUNCTION_INPUT_VECTOR3, -1600, -240, 5,
                                  default=(0.0, 0.0, 1.0))
    ins['Tint'] = fn_input(fn, 'Tint', FIT.FUNCTION_INPUT_VECTOR3, -1600, -180, 6,
                           default=(1.0, 1.0, 1.0))

    y = -100
    for name, in_type, default, sort, desc in _LAYER_CONTROLS:
        ins[name] = fn_input(fn, name, in_type, -1600, y, sort, default=default, description=desc)
        y += 50

    ins['PixelDepth'] = fn_input(fn, 'PixelDepth', FIT.FUNCTION_INPUT_SCALAR, -1600, y, 8, default=0.0)
    y += 50
    ins['bTriplanar'] = fn_input(fn, 'bTriplanar', FIT.FUNCTION_INPUT_STATIC_BOOL, -1600, y, 90)
    ins['bTileBreak'] = fn_input(fn, 'bTileBreak', FIT.FUNCTION_INPUT_STATIC_BOOL, -1600, y + 50, 91)
    ins['bParallax'] = fn_input(fn, 'bParallax', FIT.FUNCTION_INPUT_STATIC_BOOL, -1600, y + 100, 92)
    ins['bParallaxOcclusion'] = fn_input(fn, 'bParallaxOcclusion', FIT.FUNCTION_INPUT_STATIC_BOOL,
                                         -1600, y + 150, 93)
    ins['CameraVector'] = fn_input(fn, 'CameraVector', FIT.FUNCTION_INPUT_VECTOR3, -1600, y + 200, 9,
                                   default=(0.0, 0.0, 1.0))

    uv_inputs = ['UV', 'UVScale', 'UVRotation', 'UVOffsetU', 'UVOffsetV']
    coords = custom(fn, _CODE_LAYER_UV, CMOT.CMOT_FLOAT2, uv_inputs, [],
                    -1200, -560, 'Mesh UV')
    for pin in uv_inputs:
        link(ins[pin], '', coords, pin)

    tri_inputs = ['WorldPos', 'WorldNormal', 'UVOffsetU', 'UVOffsetV',
                  'TriplanarScale', 'TriplanarSharpness']
    tri = custom(fn, _CODE_LAYER_TRIPLANAR, CMOT.CMOT_FLOAT2, tri_inputs,
                 [('OutUVY', CMOT.CMOT_FLOAT2), ('OutUVZ', CMOT.CMOT_FLOAT2),
                  ('Weights', CMOT.CMOT_FLOAT3)],
                 -1200, -440, 'Triplanar coordinates')
    for pin in tri_inputs:
        link(ins[pin], '', tri, pin)

    # Height has to be known before the offset can be applied, so the depth channel is tapped once
    # at the unshifted coordinate. Both parallax nodes hang off that, and both prune with it when
    # the layer does not ask for parallax.
    view_tangent = custom(fn, _CODE_VIEW_TANGENT, CMOT.CMOT_FLOAT3, ['CameraVector'], [],
                          -1100, -700, 'View direction in tangent space')
    link(ins['CameraVector'], '', view_tangent, 'CameraVector')

    height_tap = _fn_sample(fn, ins['CRM'], ST.SAMPLERTYPE_MASKS, coords, '', -1050, -620)

    cheap = custom(fn, _CODE_PARALLAX_CHEAP, CMOT.CMOT_FLOAT2,
                   ['UV', 'ViewTangent', 'Height', 'Amount'], [], -900, -700, 'Parallax offset')
    link(coords, '', cheap, 'UV')
    link(view_tangent, '', cheap, 'ViewTangent')
    link(height_tap, 'R', cheap, 'Height')
    link(ins['ParallaxAmount'], '', cheap, 'Amount')

    pom = custom(fn, _CODE_PARALLAX_POM, CMOT.CMOT_FLOAT2,
                 ['HeightTex', 'UV', 'ViewTangent', 'Amount', 'Steps'], [],
                 -900, -560, 'Parallax occlusion')
    link(ins['CRM'], '', pom, 'HeightTex')
    link(coords, '', pom, 'UV')
    link(view_tangent, '', pom, 'ViewTangent')
    link(ins['ParallaxAmount'], '', pom, 'Amount')
    link(ins['ParallaxSteps'], '', pom, 'Steps')

    shifted = _fn_switch(fn, ins['bParallaxOcclusion'], pom, '', cheap, '', -750, -640)
    planar_uv = _fn_switch(fn, ins['bParallax'], shifted, '', coords, '', -650, -640)

    uv2_inputs = ['UV', 'UVScale', 'UVRotation', 'UVOffsetU', 'UVOffsetV', 'TileBreakScale']
    coords2 = custom(fn, _CODE_LAYER_UV2, CMOT.CMOT_FLOAT2, uv2_inputs, [],
                     -1200, -320, 'Second tiling')
    for pin in uv2_inputs:
        link(ins[pin], '', coords2, pin)

    textures = (('BC', ST.SAMPLERTYPE_COLOR), ('NRM', ST.SAMPLERTYPE_NORMAL),
                ('CRM', ST.SAMPLERTYPE_MASKS))

    taps = {}
    y_tap = -900
    for tex_name, sampler_type in textures:
        for suffix, uv_src, uv_out in (('Planar', planar_uv, ''), ('Break', coords2, ''),
                                       ('X', tri, ''),
                                       ('Y', tri, 'OutUVY'), ('Z', tri, 'OutUVZ')):
            taps[tex_name + suffix] = _fn_sample(fn, ins[tex_name], sampler_type,
                                                 uv_src, uv_out, -900, y_tap)
            y_tap += 160

    # Colour and CRM combine the same way; the normal has to be reoriented before it can be.
    finals = {}
    y_comb = -900
    for tex_name in ('BC', 'CRM'):
        combine = custom(fn, _CODE_TRI_COMBINE, CMOT.CMOT_FLOAT4,
                         ['X', 'Y', 'Z', 'Weights'], [], -500, y_comb,
                         'Triplanar blend')
        for axis in ('X', 'Y', 'Z'):
            link(taps[tex_name + axis], 'RGBA', combine, axis)
        link(tri, 'Weights', combine, 'Weights')

        # Planar only: triplanar already samples three ways, and breaking that too would be nine
        # taps to solve a repeat the projection has largely hidden.
        broke = custom(fn, _CODE_TILEBREAK, CMOT.CMOT_FLOAT4,
                       ['Base', 'Second', 'PixelDepth', 'TileBreakStart', 'TileBreakFalloff',
                        'TileBreakAmount'], [], -400, y_comb + 380, 'Distance tiling break')
        link(taps[tex_name + 'Planar'], 'RGBA', broke, 'Base')
        link(taps[tex_name + 'Break'], 'RGBA', broke, 'Second')
        for pin in ('PixelDepth', 'TileBreakStart', 'TileBreakFalloff', 'TileBreakAmount'):
            link(ins[pin], '', broke, pin)
        planar = _fn_switch(fn, ins['bTileBreak'], broke, '',
                            taps[tex_name + 'Planar'], 'RGBA', -300, y_comb + 380)

        finals[tex_name] = _fn_switch(fn, ins['bTriplanar'], combine, '', planar, '', -250, y_comb)
        y_comb += 700

    nrm_combine = custom(fn, _CODE_TRI_NORMAL, CMOT.CMOT_FLOAT3,
                         ['NX', 'NY', 'NZ', 'GeoNormal', 'Weights'], [], -500, y_comb,
                         'Triplanar normal blend')
    for axis, pin in (('X', 'NX'), ('Y', 'NY'), ('Z', 'NZ')):
        link(taps['NRM' + axis], 'RGB', nrm_combine, pin)
    link(ins['WorldNormal'], '', nrm_combine, 'GeoNormal')
    link(tri, 'Weights', nrm_combine, 'Weights')
    nrm_broke = custom(fn, _CODE_TILEBREAK_NORMAL, CMOT.CMOT_FLOAT3,
                       ['Base', 'Second', 'PixelDepth', 'TileBreakStart', 'TileBreakFalloff',
                        'TileBreakAmount'], [], -400, y_comb + 380, 'Distance tiling break')
    link(taps['NRMPlanar'], 'RGB', nrm_broke, 'Base')
    link(taps['NRMBreak'], 'RGB', nrm_broke, 'Second')
    for pin in ('PixelDepth', 'TileBreakStart', 'TileBreakFalloff', 'TileBreakAmount'):
        link(ins[pin], '', nrm_broke, pin)
    nrm_planar = _fn_switch(fn, ins['bTileBreak'], nrm_broke, '', taps['NRMPlanar'], 'RGB',
                            -300, y_comb + 380)

    finals['NRM'] = _fn_switch(fn, ins['bTriplanar'], nrm_combine, '', nrm_planar, '', -250, y_comb)

    grade_inputs = ['BC', 'NRM', 'CRM', 'Tint',
                    'NormalIntensity', 'NormalFlipY',
                    'RoughnessMin', 'RoughnessMax', 'MetallicScale', 'TransmissionScale',
                    'CavityContrast', 'HeightBias',
                    'HueShift', 'Saturation', 'Value', 'Contrast']
    grade = custom(fn, _CODE_LAYER_GRADE, CMOT.CMOT_FLOAT3, grade_inputs,
                   [('OutNormal', CMOT.CMOT_FLOAT3), ('OutRoughness', CMOT.CMOT_FLOAT1),
                    ('OutMetallic', CMOT.CMOT_FLOAT1), ('OutTransmission', CMOT.CMOT_FLOAT1),
                    ('OutCavity', CMOT.CMOT_FLOAT1), ('OutHeight', CMOT.CMOT_FLOAT1),
                    ('OutAlpha', CMOT.CMOT_FLOAT1)],
                   100, -300, 'Grade the sampled layer')
    for pin in grade_inputs:
        if pin in finals:
            link(finals[pin], '', grade, pin)
        else:
            link(ins[pin], '', grade, pin)

    for i, name in enumerate(_LAYER_OUTPUTS):
        link(grade, _LAYER_OUTPUT_PINS[i], fn_output(fn, name, 500, -300 + 60 * i, i), '')

    _finish_fn(fn)
    save(fn)
    _log('built MF_MobSurfaceLayer')
    return fn


# ---------------------------------------------------------------------------
# MF_MobLayerBlend3
# ---------------------------------------------------------------------------

_CODE_BLEND3 = """
float3 W = MobLayerWeights3(Height0, Height1, Height2, Weight1, Weight2, Contrast, HeightAmount);

OutNormal = MobBlendNormal3(Normal0, Normal1, Normal2, W);
OutRoughness = saturate(dot(float3(Roughness0, Roughness1, Roughness2), W));
OutMetallic = saturate(dot(float3(Metallic0, Metallic1, Metallic2), W));
OutTransmission = saturate(dot(float3(Transmission0, Transmission1, Transmission2), W));
OutCavity = saturate(dot(float3(Cavity0, Cavity1, Cavity2), W));
OutHeight = saturate(dot(float3(Height0, Height1, Height2), W));
OutAlpha = saturate(dot(float3(Alpha0, Alpha1, Alpha2), W));
OutWeights = W;

return MobBlend3(BaseColor0, BaseColor1, BaseColor2, W);
"""


def build_blend_function():
    """MF_MobLayerBlend3: folds three graded layers into one set of attributes.

    bLayer1 and bLayer2 route the unused layer's inputs back to layer 0. A material function input
    that no live branch reads is never compiled, so switching a layer off takes its twelve texture
    samples and its grade with it rather than just multiplying the result by zero.
    """
    fn = get_or_create_function(
        'MF_MobLayerBlend3',
        'Blends three graded surface layers by two paint weights, resolved against each layer\'s '
        'cavity so the layers interlock instead of cross-fading. Layers 1 and 2 are gated by '
        'static bools and cost nothing when off.')

    ins = {}
    y = -700
    for i, layer in enumerate(LAYERS):
        for j, attr in enumerate(_LAYER_OUTPUTS):
            name = attr + str(i)
            in_type = (FIT.FUNCTION_INPUT_VECTOR3 if attr in ('BaseColor', 'Normal')
                       else FIT.FUNCTION_INPUT_SCALAR)
            default = ((0.5, 0.5, 0.5) if attr == 'BaseColor' else
                       (0.0, 0.0, 1.0) if attr == 'Normal' else
                       0.5 if attr in ('Roughness', 'Cavity', 'Height') else
                       1.0 if attr == 'Alpha' else 0.0)
            ins[name] = fn_input(fn, name, in_type, -900, y, i * 10 + j, default=default)
            y += 50
        y += 30

    ins['Weight1'] = fn_input(fn, 'Weight1', FIT.FUNCTION_INPUT_SCALAR, -900, y, 60, default=0.0)
    ins['Weight2'] = fn_input(fn, 'Weight2', FIT.FUNCTION_INPUT_SCALAR, -900, y + 50, 61, default=0.0)
    ins['Contrast'] = fn_input(fn, 'Contrast', FIT.FUNCTION_INPUT_SCALAR, -900, y + 100, 62,
                               default=0.5, description='Width of the band the layers interlock over')
    ins['HeightAmount'] = fn_input(fn, 'HeightAmount', FIT.FUNCTION_INPUT_SCALAR, -900, y + 150, 63,
                                   default=0.5,
                                   description='0 is a plain cross-fade, 1 is a pure height interlock')
    ins['bLayer1'] = fn_input(fn, 'bLayer1', FIT.FUNCTION_INPUT_STATIC_BOOL, -900, y + 200, 90)
    ins['bLayer2'] = fn_input(fn, 'bLayer2', FIT.FUNCTION_INPUT_STATIC_BOOL, -900, y + 250, 91)

    zero = _fn_const(fn, 0.0, -600, y + 300)

    # Layer 0 stands in for a disabled layer so the disabled branch has nothing left to compile.
    routed = {}
    sy = -700
    for i, gate in ((1, 'bLayer1'), (2, 'bLayer2')):
        for attr in _LAYER_OUTPUTS:
            routed[attr + str(i)] = _fn_switch(fn, ins[gate],
                                               ins[attr + str(i)], '',
                                               ins[attr + '0'], '', -600, sy)
            sy += 50
        sy += 30
    for attr in _LAYER_OUTPUTS:
        routed[attr + '0'] = ins[attr + '0']

    routed['Weight1'] = _fn_switch(fn, ins['bLayer1'], ins['Weight1'], '', zero, '', -600, sy)
    routed['Weight2'] = _fn_switch(fn, ins['bLayer2'], ins['Weight2'], '', zero, '', -600, sy + 50)

    blend_inputs = [attr + str(i) for i in range(3) for attr in _LAYER_OUTPUTS]
    blend_inputs += ['Weight1', 'Weight2', 'Contrast', 'HeightAmount']
    blend = custom(fn, _CODE_BLEND3, CMOT.CMOT_FLOAT3, blend_inputs,
                   [('OutNormal', CMOT.CMOT_FLOAT3), ('OutRoughness', CMOT.CMOT_FLOAT1),
                    ('OutMetallic', CMOT.CMOT_FLOAT1), ('OutTransmission', CMOT.CMOT_FLOAT1),
                    ('OutCavity', CMOT.CMOT_FLOAT1), ('OutHeight', CMOT.CMOT_FLOAT1),
                    ('OutAlpha', CMOT.CMOT_FLOAT1), ('OutWeights', CMOT.CMOT_FLOAT3)],
                   -200, -300, 'Height-aware three way blend')
    for pin in blend_inputs:
        src = routed.get(pin, ins.get(pin))
        link(src, '', blend, pin)

    for i, name in enumerate(_LAYER_OUTPUTS):
        link(blend, _LAYER_OUTPUT_PINS[i], fn_output(fn, name, 200, -300 + 60 * i, i), '')
    # Only the blend knows these, and a debug view of a weight is the whole point of having one.
    link(blend, 'OutWeights', fn_output(fn, 'Weights', 200, -300 + 60 * len(_LAYER_OUTPUTS),
                                        len(_LAYER_OUTPUTS)), '')

    _finish_fn(fn)
    save(fn)
    _log('built MF_MobLayerBlend3')
    return fn


# ---------------------------------------------------------------------------
# MF_MobColorVariation
# ---------------------------------------------------------------------------

# Per instance, set on the component, so one material instance serves thousands of actors that all
# look different. A hash of position cannot do that: it gives every copy a different tint, but
# never the tint somebody chose.
_CODE_TRAMPLE_UV = """
float In;
float2 UV = MobTrampleUV(WorldPos, Centre, Extent.xy, In);

// One texel along each axis, in UV rather than world units, so the two neighbours the slope is
// measured from are the texels either side and not some fraction of one.
float2 Step = Extent.z / max(Extent.xy * 2.0f, float2(MOB_EPS, MOB_EPS));

OutAlongX = UV + float2(Step.x, 0.0f);
OutAlongY = UV + float2(0.0f, Step.y);
OutInside = In;
return UV;
"""

_CODE_TRAMPLE_READ = """
float2 G;
float M = MobTrampleDepth(Centre, AlongX, AlongY, Inside, Depth, Extent.z, G);
OutGradient = G;
return M;
"""

_CODE_TRAMPLE_APPLY = """
float3 N;
float R;
float3 Col = MobApplyTrample(BaseColor, Normal, Roughness, Gradient, Mask,
                             Darkening, RoughnessTarget, NormalStrength,
                             Parameters.TangentToWorld, N, R);
OutNormal = N;
OutRoughness = R;
return Col;
"""


_CODE_ACCUMULATION = """
// Trample takes the covering back off rather than scaling what settles, so a print through snow is
// the surface showing again and not a thinner snow.
float Fall = Amount * saturate(1.0f - Trample * TrampleErase);
float Mask = MobAccumulation(WorldNormalZ, Cavity, Noise, Fall, Facing, CavityBias, NoiseAmount);
float3 Col = MobApplyAccumulation(BaseColor, Normal, Roughness, Colour, CoverRoughness, Mask,
                                  OutNormal, OutRoughness);
OutMask = Mask;
return Col;
"""

_CODE_RIPPLE_UV = """
float2 A, B;
MobRippleCoords(UV, Time, Scale, Speed, A, B);
OutB = B;
return A;
"""

_CODE_RIPPLES = """
return MobRainRipples(Normal, RippleA, RippleB, Puddle, Strength);
"""

_CODE_WIND = """
return MobWind(WorldPos, Pivot, Wind, Time, Strength, Speed, FlutterStrength, FlutterSpeed,
               GustSize, Height, Weight, Vary);
"""

# Every slot in one node. A Custom node emits its whole body, so a node per slot would be a copy of
# the helper per slot.
_CODE_RUSTLE = """
float2 Lean = 0.0f;
%s
return MobRustle(WorldPos, Pivot, Lean, Weight, Time, Bend, Wobble, Frequency, MaskFalloff);
""" % '\n'.join(
    'Lean += MobRustleLean(Pivot, Sphere%d, Push%d, Tail%d, Damping);' % (i, i, i)
    for i in range(RUSTLE_SLOTS))

_CODE_TRANSMISSION = """
return MobTransmission(Color, Mask, Amount);
"""

RUSTLE_DESC = (
    'Lets bodies moving through the plant push it about. The game writes where they are into '
    'MPC_MobRustle; nothing has to be wired per instance.\n\n'
    'Off, the term compiles away entirely, so a plant nobody can reach costs nothing for it.'
)

# The two UV channels Bake Foliage Pivots writes: XY in the first, Z and the stiffness in the next.
RUSTLE_PIVOT_UV = 1

_CODE_LEAF_PIVOT = """
return float3(PivotXY.x, PivotXY.y, PivotZW.x);
"""

_CODE_SEE_THROUGH = """
return (Pivot - WorldPos - Moved) * MobSeeThrough(Pivot, Camera, Seen, Soft);
"""

SEE_THROUGH_DESC = (
    'Shrinks away the leaves between the camera and whoever is at Seen in MPC_MobRustle, so a crown '
    'never hides them. Its shadow stays whole.\n\n'
    'Needs baked leaf pivots, as bRustlePerLeafPivot does. Does nothing until the game writes Seen.'
)

RUSTLE_PER_LEAF_DESC = (
    'Swings each leaf about its own stem instead of swinging the whole plant about its base.\n\n'
    'Needs the mesh to have been through Mat > Bake Foliage Pivots, which writes the pivots into '
    'UV1 and UV2 and the stiffness into vertex colour red. On an unbaked mesh those channels hold '
    'nothing and the plant collapses towards its origin, so this is off until a mesh has been '
    'baked.\n\n'
    'Leave it off for grass and any other clump that should move as one piece: swinging about the '
    'instance pivot is both right and cheaper there.'
)

RUSTLE_BEND_DESC = (
    'How far the plant tips away from whoever is in it, in degrees, at full force.\n\n'
    'The steady part of the lean. This is the one to reach for first: it is what parting reads as, '
    'and the wobble on top of it is only decoration.'
)

RUSTLE_WOBBLE_DESC = (
    'How far the plant swings either side of that lean, in degrees.\n\n'
    'Past about half the bend it stops reading as a plant recovering and starts reading as a plant '
    'flapping.'
)

RUSTLE_FREQUENCY_DESC = (
    'How fast it swings, in radians a second. Low is a heavy branch, high is a light blade.'
)

RUSTLE_DAMPING_DESC = (
    'How quickly the swing dies once whoever caused it has stopped or gone.\n\n'
    'A stiff shrub against a loose sapling. Around 3 settles in about a second; below 1 the plant '
    'goes on nodding for several.'
)

RUSTLE_MASK_DESC = (
    'How sharply vertex colour red decides which part of the plant gives.\n\n'
    'Above 1 keeps the base stiffer and moves the weight of the swing into the tips. Unpainted '
    'geometry is white whatever this says, so the whole plant swings rigidly about its pivot, which '
    'for a grass clump is already right.'
)

TRANSMISSION_AMOUNT_DESC = (
    'How much light comes through the leaf, over the whole plant. The subsurface colour already '
    'carries an amount in how bright it is; this is the one knob to reach for once that colour is '
    'the colour you want.'
)

TRANSMISSION_MAP_DESC = (
    'Reads the blue channel of the CRM as how thin the surface is, so a leaf tip glows and a stem '
    'or a vein stays opaque. Off, the whole plant transmits alike.\n\n'
    'Off by default because blue is metallic on every other master, and art repacked from an ORM '
    'has metallic zero there. Turning this on against such a pack puts no light through the plant '
    'at all. Repack blue as transmission first: Mob > Remap Texture Channels, target CRT.'
)

_CODE_DEBUG = """
return MobDebugView((int)Mode, Weights, Cavity, Normal, Wetness, Height, VertexColour,
                    Trample, Accumulation, Transmission) * max(Exposure, 0.0f);
"""

DEBUG_ENUM = '/Script/MobMaterials.EMobDebugView'

DEBUG_MODE_DESC = (
    'Which intermediate to draw instead of the shaded surface. Only read when Debug is on.\n\n'
    'Layer weights are the ones worth looking at first: a weight that is wrong reads as a texture '
    'choice in the final image, so there is nothing else to see it in.'
)

DEBUG_SWITCH_DESC = (
    'Draws Debug Mode to emissive with the base colour blacked out, so what is on screen is the '
    'value rather than the value times whatever the light was doing. Off costs nothing: the whole '
    'debug branch is compiled out.'
)

DEBUG_EXPOSURE_DESC = (
    'Scales the debug view before it is drawn. Several of these are near white on their own - a '
    'height that never leaves the top of its range, a weight sitting at one - and turning this '
    'down is what brings the variation in them back into a range the eye can read.'
)

_CODE_PRIMITIVE = """
float3 Col = BaseColor * lerp(1.0f.xxx, Tint, saturate(TintAmount));
OutRoughness = saturate(Roughness + RoughnessOffset);
OutWetness = saturate(Wetness + WetnessOffset);
return max(Col, 0.0f);
"""

_CODE_VARIATION = """
float3 Col = MobColorVariation(BaseColor, MobHash13(ObjectPos), HueRange, SaturationRange, ValueRange);
return MobMacroVariation(Col, MacroNoise, TintA, TintB, MacroTintAmount, MacroValueAmount);
"""


def build_variation_function():
    """MF_MobColorVariation: breaks up a repeated asset.

    Two independent sources. The per-object hash gives every copy of a mesh its own tint, which is
    what stops a row of identical crates reading as one object. The macro noise varies across a
    single mesh, which is the only thing that helps on a long wall or a building.
    """
    fn = get_or_create_function(
        'MF_MobColorVariation',
        'Per-object hue, saturation and value variation, plus optional low frequency world-space '
        'noise. Both are gated by static bools.')

    ins = {}
    ins['BaseColor'] = fn_input(fn, 'BaseColor', FIT.FUNCTION_INPUT_VECTOR3, -900, -400, 0,
                                default=(0.5, 0.5, 0.5))
    ins['ObjectPos'] = fn_input(fn, 'ObjectPos', FIT.FUNCTION_INPUT_VECTOR3, -900, -340, 1,
                                default=(0.0, 0.0, 0.0))
    ins['WorldPos'] = fn_input(fn, 'WorldPos', FIT.FUNCTION_INPUT_VECTOR3, -900, -280, 2,
                               default=(0.0, 0.0, 0.0))
    ins['NoiseTexture'] = fn_input(fn, 'NoiseTexture', FIT.FUNCTION_INPUT_TEXTURE2D, -900, -220, 3)
    ins['TintA'] = fn_input(fn, 'TintA', FIT.FUNCTION_INPUT_VECTOR3, -900, -160, 4,
                            default=(1.0, 1.0, 1.0))
    ins['TintB'] = fn_input(fn, 'TintB', FIT.FUNCTION_INPUT_VECTOR3, -900, -100, 5,
                            default=(1.0, 1.0, 1.0))

    scalars = [('HueRange', 8.0, 10), ('SaturationRange', 0.1, 11), ('ValueRange', 0.1, 12),
               ('NoiseScale', 0.002, 20), ('MacroTintAmount', 0.5, 21), ('MacroValueAmount', 0.25, 22)]
    y = -40
    for name, default, sort in scalars:
        ins[name] = fn_input(fn, name, FIT.FUNCTION_INPUT_SCALAR, -900, y, sort, default=default)
        y += 50

    ins['bEnabled'] = fn_input(fn, 'bEnabled', FIT.FUNCTION_INPUT_STATIC_BOOL, -900, y, 90)
    ins['bMacro'] = fn_input(fn, 'bMacro', FIT.FUNCTION_INPUT_STATIC_BOOL, -900, y + 50, 91)

    noise_uv = custom(fn, 'return WorldPos.xy * Scale;', CMOT.CMOT_FLOAT2,
                      ['WorldPos', 'Scale'], [], -600, -220, 'Macro noise coordinates')
    link(ins['WorldPos'], '', noise_uv, 'WorldPos')
    link(ins['NoiseScale'], '', noise_uv, 'Scale')
    noise = _fn_sample(fn, ins['NoiseTexture'], ST.SAMPLERTYPE_MASKS,
                       noise_uv, '', -400, -220)

    flat = _fn_const(fn, 0.5, -400, -120)
    noise_value = _fn_switch(fn, ins['bMacro'], noise, 'R', flat, '', -200, -220)

    var_inputs = ['BaseColor', 'ObjectPos', 'MacroNoise', 'TintA', 'TintB',
                  'HueRange', 'SaturationRange', 'ValueRange',
                  'MacroTintAmount', 'MacroValueAmount']
    var = custom(fn, _CODE_VARIATION, CMOT.CMOT_FLOAT3, var_inputs, [], 0, -400, 'Colour variation')
    for pin in var_inputs:
        if pin == 'MacroNoise':
            link(noise_value, '', var, pin)
        else:
            link(ins[pin], '', var, pin)

    result = _fn_switch(fn, ins['bEnabled'], var, '', ins['BaseColor'], '', 250, -400)
    link(result, '', fn_output(fn, 'BaseColor', 450, -400, 0), '')

    _finish_fn(fn)
    save(fn)
    _log('built MF_MobColorVariation')
    return fn


# ---------------------------------------------------------------------------
# MF_MobSurfaceWetness
# ---------------------------------------------------------------------------

_CODE_WETNESS = """
float3 Col = MobWetness(
    BaseColor, Normal, Roughness, Specular, Cavity, WorldNormalZ,
    saturate(Amount * LocalAmount + PaintWeight),
    Darkening, RoughnessTarget, NormalFlatten, SpecularTarget,
    PorosityAmount, PuddleDepth, PuddleRoughness, PuddleFacing,
    OutNormal, OutRoughness, OutSpecular, OutMask, OutPuddle);
return Col;
"""

_WETNESS_OUTPUTS = ['BaseColor', 'Normal', 'Roughness', 'Specular', 'Mask', 'Puddle']


def build_wetness_function():
    """MF_MobSurfaceWetness: darkens and smooths a wet surface.

    Amount is the global weather value, so the whole world goes wet together. LocalAmount lets an
    interior instance opt out without needing its own permutation, and PaintWeight lets a mesh
    hold water where the artist painted it.
    """
    fn = get_or_create_function(
        'MF_MobSurfaceWetness',
        'Cavity-driven wetness. Water reaches the crevices first, standing water flattens the '
        'surface out completely. Gated by a static bool.')

    ins = {}
    ins['BaseColor'] = fn_input(fn, 'BaseColor', FIT.FUNCTION_INPUT_VECTOR3, -900, -500, 0,
                                default=(0.5, 0.5, 0.5))
    ins['Normal'] = fn_input(fn, 'Normal', FIT.FUNCTION_INPUT_VECTOR3, -900, -440, 1,
                             default=(0.0, 0.0, 1.0))
    ins['Roughness'] = fn_input(fn, 'Roughness', FIT.FUNCTION_INPUT_SCALAR, -900, -380, 2, default=0.5)
    ins['Specular'] = fn_input(fn, 'Specular', FIT.FUNCTION_INPUT_SCALAR, -900, -330, 3, default=0.5)
    ins['Cavity'] = fn_input(fn, 'Cavity', FIT.FUNCTION_INPUT_SCALAR, -900, -280, 4, default=1.0)
    ins['WorldNormalZ'] = fn_input(fn, 'WorldNormalZ', FIT.FUNCTION_INPUT_SCALAR, -900, -230, 5,
                                   default=1.0, description='World normal Z; gates standing water to up-facing surfaces')
    ins['Amount'] = fn_input(fn, 'Amount', FIT.FUNCTION_INPUT_SCALAR, -900, -180, 6, default=0.0,
                             description='Global weather wetness')
    ins['LocalAmount'] = fn_input(fn, 'LocalAmount', FIT.FUNCTION_INPUT_SCALAR, -900, -130, 7, default=1.0)
    ins['PaintWeight'] = fn_input(fn, 'PaintWeight', FIT.FUNCTION_INPUT_SCALAR, -900, -80, 8, default=0.0)

    scalars = [('Darkening', 0.55, 20), ('RoughnessTarget', 0.25, 21), ('NormalFlatten', 0.4, 22),
               ('SpecularTarget', 0.5, 23), ('PorosityAmount', 1.0, 24),
               ('PuddleDepth', 0.15, 30), ('PuddleRoughness', 0.05, 31), ('PuddleFacing', 0.8, 32)]
    y = -20
    for name, default, sort in scalars:
        ins[name] = fn_input(fn, name, FIT.FUNCTION_INPUT_SCALAR, -900, y, sort, default=default)
        y += 50

    ins['bEnabled'] = fn_input(fn, 'bEnabled', FIT.FUNCTION_INPUT_STATIC_BOOL, -900, y, 90)

    wet_inputs = ['BaseColor', 'Normal', 'Roughness', 'Specular', 'Cavity', 'WorldNormalZ',
                  'Amount', 'LocalAmount', 'PaintWeight'] + [s[0] for s in scalars]
    wet = custom(fn, _CODE_WETNESS, CMOT.CMOT_FLOAT3, wet_inputs,
                 [('OutNormal', CMOT.CMOT_FLOAT3), ('OutRoughness', CMOT.CMOT_FLOAT1),
                  ('OutSpecular', CMOT.CMOT_FLOAT1), ('OutMask', CMOT.CMOT_FLOAT1),
                  ('OutPuddle', CMOT.CMOT_FLOAT1)],
                 -400, -400, 'Wetness')
    for pin in wet_inputs:
        link(ins[pin], '', wet, pin)

    zero = _fn_const(fn, 0.0, -400, 200)
    dry = [(ins['BaseColor'], ''), (ins['Normal'], ''), (ins['Roughness'], ''),
           (ins['Specular'], ''), (zero, ''), (zero, '')]
    wet_out = ['', 'OutNormal', 'OutRoughness', 'OutSpecular', 'OutMask', 'OutPuddle']

    for i, name in enumerate(_WETNESS_OUTPUTS):
        sw = _fn_switch(fn, ins['bEnabled'], wet, wet_out[i], dry[i][0], dry[i][1], -100, -400 + 60 * i)
        link(sw, '', fn_output(fn, name, 150, -400 + 60 * i, i), '')

    _finish_fn(fn)
    save(fn)
    _log('built MF_MobSurfaceWetness')
    return fn


# ---------------------------------------------------------------------------
# MF_MobSurfaceEmissive
# ---------------------------------------------------------------------------

def build_emissive_function():
    """MF_MobSurfaceEmissive: a masked glow, or the base colour glowing where its alpha is set.

    bFromBaseColorAlpha picks the source and bEnabled gates both. Switched ahead of the gate so the
    mask's sample leaves with its branch when the alpha is the source.
    """
    fn = get_or_create_function(
        'MF_MobSurfaceEmissive',
        'Emissive colour from a mask texture, or from the base colour times its alpha when '
        'bFromBaseColorAlpha is on. Gated by a static bool, so a material that does not glow '
        'neither samples the mask nor writes the pin.')

    tex = fn_input(fn, 'MaskTexture', FIT.FUNCTION_INPUT_TEXTURE2D, -700, -300, 0)
    uv = fn_input(fn, 'UV', FIT.FUNCTION_INPUT_VECTOR2, -700, -240, 1, default=(0.0, 0.0))
    color = fn_input(fn, 'Color', FIT.FUNCTION_INPUT_VECTOR3, -700, -180, 2, default=(1.0, 1.0, 1.0))
    intensity = fn_input(fn, 'Intensity', FIT.FUNCTION_INPUT_SCALAR, -700, -120, 3, default=1.0)
    base = fn_input(fn, 'BaseColor', FIT.FUNCTION_INPUT_VECTOR3, -700, 0, 4, default=(0.0, 0.0, 0.0),
                    description='Blended layer colour, before variation and weather')
    alpha = fn_input(fn, 'Alpha', FIT.FUNCTION_INPUT_SCALAR, -700, 60, 5, default=0.0,
                     description='Blended base colour alpha')
    enabled = fn_input(fn, 'bEnabled', FIT.FUNCTION_INPUT_STATIC_BOOL, -700, -60, 90)
    from_alpha = fn_input(fn, 'bFromBaseColorAlpha', FIT.FUNCTION_INPUT_STATIC_BOOL, -700, 120, 91)

    sample = _fn_sample(fn, tex, ST.SAMPLERTYPE_COLOR, uv, '', -400, -300)
    glow = custom(fn, 'return Mask.rgb * Color * Intensity;', CMOT.CMOT_FLOAT3,
                  ['Mask', 'Color', 'Intensity'], [], -150, -300, 'Emissive')
    link(sample, 'RGBA', glow, 'Mask')
    link(color, '', glow, 'Color')
    link(intensity, '', glow, 'Intensity')

    alpha_glow = custom(fn, 'return BaseColor * Alpha * Color * Intensity;', CMOT.CMOT_FLOAT3,
                        ['BaseColor', 'Alpha', 'Color', 'Intensity'], [], -150, 0,
                        'Emissive from base colour alpha')
    link(base, '', alpha_glow, 'BaseColor')
    link(alpha, '', alpha_glow, 'Alpha')
    link(color, '', alpha_glow, 'Color')
    link(intensity, '', alpha_glow, 'Intensity')

    source = _fn_switch(fn, from_alpha, alpha_glow, '', glow, '', 0, -300)

    off = _fn_const3(fn, (0.0, 0.0, 0.0), -150, -180)
    result = _fn_switch(fn, enabled, source, '', off, '', 100, -300)
    link(result, '', fn_output(fn, 'Emissive', 300, -300, 0), '')

    _finish_fn(fn)
    save(fn)
    _log('built MF_MobSurfaceEmissive')
    return fn


# ---------------------------------------------------------------------------
# MF_MobSurfaceFinalise
# ---------------------------------------------------------------------------

_CODE_DETAIL = """
return MobDetailNormal(Normal, Detail.rgb, Strength, MobDistanceFade(PixelDepth, FadeStart, FadeLength));
"""

_CODE_FINALISE = """
float3 Col = MobApplyCavity(BaseColor, Cavity, CavityColorAmount);
Col *= lerp(1.0f, VertexShade, saturate(VertexShadeAmount));

float Rough;
float3 N = MobDistanceClamp(Normal, Roughness, PixelDepth, FadeStart, FadeLength,
                            DistanceNormalFlatten, DistanceRoughnessFloor, Rough);

OutNormal = N;
OutRoughness = Rough;
OutSpecular = saturate(Specular * lerp(1.0f, Cavity, saturate(CavitySpecularAmount)));
return max(Col, 0.0f);
"""


def build_finalise_function():
    """MF_MobSurfaceFinalise: cavity into the shading, then the distance clamp.

    Cavity is micro shadowing: it multiplies BaseColor and Specular and never touches the AO pin,
    which is what keeps it from doubling up with the renderer's own occlusion.

    The distance clamp is not optional polish. The project ships FXAA with no temporal filter, so
    normal and specular detail smaller than a pixel has nothing to resolve it and crawls; taking it
    out in the material is the only place that can be fixed.
    """
    fn = get_or_create_function(
        'MF_MobSurfaceFinalise',
        'Applies cavity to base colour and specular, then flattens normals and floors roughness '
        'with distance so sub-pixel detail stops aliasing under FXAA.')

    ins = {}
    ins['BaseColor'] = fn_input(fn, 'BaseColor', FIT.FUNCTION_INPUT_VECTOR3, -700, -400, 0,
                                default=(0.5, 0.5, 0.5))
    ins['Normal'] = fn_input(fn, 'Normal', FIT.FUNCTION_INPUT_VECTOR3, -700, -340, 1,
                             default=(0.0, 0.0, 1.0))
    ins['Roughness'] = fn_input(fn, 'Roughness', FIT.FUNCTION_INPUT_SCALAR, -700, -280, 2, default=0.5)
    ins['Specular'] = fn_input(fn, 'Specular', FIT.FUNCTION_INPUT_SCALAR, -700, -230, 3, default=0.5)
    ins['Cavity'] = fn_input(fn, 'Cavity', FIT.FUNCTION_INPUT_SCALAR, -700, -180, 4, default=1.0)
    ins['VertexShade'] = fn_input(fn, 'VertexShade', FIT.FUNCTION_INPUT_SCALAR, -700, -130, 5,
                                  default=1.0, description='Painted darkening, vertex colour alpha')
    ins['PixelDepth'] = fn_input(fn, 'PixelDepth', FIT.FUNCTION_INPUT_SCALAR, -700, -80, 6, default=0.0)
    ins['DetailTexture'] = fn_input(fn, 'DetailTexture', FIT.FUNCTION_INPUT_TEXTURE2D, -700, -30, 7)
    ins['DetailUV'] = fn_input(fn, 'DetailUV', FIT.FUNCTION_INPUT_VECTOR2, -700, 20, 8,
                               default=(0.0, 0.0))
    ins['bDetail'] = fn_input(fn, 'bDetail', FIT.FUNCTION_INPUT_STATIC_BOOL, -700, 70, 90)

    scalars = [('DetailStrength', 0.5, 15),
               ('CavityColorAmount', 0.5, 10), ('CavitySpecularAmount', 0.5, 11),
               ('VertexShadeAmount', 1.0, 12),
               ('FadeStart', 2000.0, 20), ('FadeLength', 6000.0, 21),
               ('DistanceNormalFlatten', 0.6, 22), ('DistanceRoughnessFloor', 0.4, 23)]
    y = -20
    for name, default, sort in scalars:
        ins[name] = fn_input(fn, name, FIT.FUNCTION_INPUT_SCALAR, -700, y, sort, default=default)
        y += 50

    # One tap for the whole material rather than one per layer: a detail normal is the same
    # high-frequency break whichever layer it lands on, and three of them would cost three samples
    # to say the same thing.
    detail_sample = _fn_sample(fn, ins['DetailTexture'], ST.SAMPLERTYPE_NORMAL,
                               ins['DetailUV'], '', -520, 60)
    detailed = custom(fn, _CODE_DETAIL, CMOT.CMOT_FLOAT3,
                      ['Normal', 'Detail', 'Strength', 'PixelDepth', 'FadeStart', 'FadeLength'],
                      [], -420, 60, 'Detail normal')
    link(ins['Normal'], '', detailed, 'Normal')
    link(detail_sample, 'RGB', detailed, 'Detail')
    link(ins['DetailStrength'], '', detailed, 'Strength')
    for pin in ('PixelDepth', 'FadeStart', 'FadeLength'):
        link(ins[pin], '', detailed, pin)
    normal_in = _fn_switch(fn, ins['bDetail'], detailed, '', ins['Normal'], '', -360, 60)

    final_inputs = ['BaseColor', 'Normal', 'Roughness', 'Specular', 'Cavity', 'VertexShade',
                    'PixelDepth'] + [s[0] for s in scalars]
    final = custom(fn, _CODE_FINALISE, CMOT.CMOT_FLOAT3, final_inputs,
                   [('OutNormal', CMOT.CMOT_FLOAT3), ('OutRoughness', CMOT.CMOT_FLOAT1),
                    ('OutSpecular', CMOT.CMOT_FLOAT1)],
                   -300, -300, 'Finalise')
    for pin in final_inputs:
        link(normal_in if pin == 'Normal' else ins[pin], '', final, pin)

    for i, (name, out) in enumerate((('BaseColor', ''), ('Normal', 'OutNormal'),
                                     ('Roughness', 'OutRoughness'), ('Specular', 'OutSpecular'))):
        link(final, out, fn_output(fn, name, 0, -300 + 60 * i, i), '')

    _finish_fn(fn)
    save(fn)
    _log('built MF_MobSurfaceFinalise')
    return fn


def build_functions():
    build_layer_function()
    build_blend_function()
    build_variation_function()
    build_wetness_function()
    build_emissive_function()
    build_finalise_function()
    _log('functions ready')


# ---------------------------------------------------------------------------
# Weather parameters
# ---------------------------------------------------------------------------

def ensure_weather_parameters():
    """Creates the weather collection if absent and makes sure it carries the weather and the wind.

    Point WEATHER_MPC at a collection the project already uses if there is one: each collection
    costs a uniform buffer, so two floats do not deserve their own.
    """
    if EAL.does_asset_exist(WEATHER_MPC):
        mpc = unreal.load_asset(WEATHER_MPC)
    else:
        package, _, name = WEATHER_MPC.rpartition('/')
        mpc = _tools().create_asset(name, package, unreal.MaterialParameterCollection,
                                    unreal.MaterialParameterCollectionFactoryNew())
    if mpc is None:
        raise RuntimeError('could not create %s' % WEATHER_MPC)

    existing = list(mpc.get_editor_property('scalar_parameters'))
    names = [str(p.get_editor_property('parameter_name')) for p in existing]
    added = []
    for name, default in ((WEATHER_PARAM, 0.0), ('PuddleAmount', 1.0), (SNOW_PARAM, 0.0),
                          (SKY_YAW_PARAM, 0.0)):
        if name in names:
            continue
        p = unreal.CollectionScalarParameter()
        p.set_editor_property('parameter_name', name)
        p.set_editor_property('default_value', float(default))
        existing.append(p)
        added.append(name)

    if added:
        mpc.set_editor_property('scalar_parameters', existing)

    vectors = list(mpc.get_editor_property('vector_parameters'))
    if WIND_PARAM not in [str(p.get_editor_property('parameter_name')) for p in vectors]:
        p = unreal.CollectionVectorParameter()
        p.set_editor_property('parameter_name', WIND_PARAM)
        p.set_editor_property('default_value', unreal.LinearColor(*WIND_DEFAULT))
        vectors.append(p)
        added.append(WIND_PARAM)
        mpc.set_editor_property('vector_parameters', vectors)

    if added:
        save(mpc)

    # So the toolbar can find it, and so a second generate reuses this one rather than making
    # another beside the next master.
    if RECIPE is not None and RECIPE.get_editor_property('weather_collection') is None:
        RECIPE.set_editor_property('weather_collection', mpc)
        save(RECIPE)
        _log('recipe now points at %s' % WEATHER_MPC)
    _log('weather parameters ready%s' % (' (added %s)' % ', '.join(added) if added else ''))
    return mpc


def ensure_trample_parameters():
    """Creates the trample collection if absent and makes sure it carries the volume's bounds.

    A collection rather than parameters on the instance because AMobTrampleVolume writes them at
    runtime, and every material reading one volume has to agree about where that volume is.
    """
    if EAL.does_asset_exist(TRAMPLE_MPC):
        mpc = unreal.load_asset(TRAMPLE_MPC)
    else:
        package, _, name = TRAMPLE_MPC.rpartition('/')
        mpc = _tools().create_asset(name, package, unreal.MaterialParameterCollection,
                                    unreal.MaterialParameterCollectionFactoryNew())
    if mpc is None:
        raise RuntimeError('could not create %s' % TRAMPLE_MPC)

    existing = list(mpc.get_editor_property('vector_parameters'))
    names = [str(p.get_editor_property('parameter_name')) for p in existing]
    added = []
    for name, default in ((TRAMPLE_CENTRE_PARAM, (0.0, 0.0, 0.0, 0.0)),
                          (TRAMPLE_EXTENT_PARAM, (1000.0, 1000.0, 4.0, 0.0))):
        if name in names:
            continue
        p = unreal.CollectionVectorParameter()
        p.set_editor_property('parameter_name', name)
        p.set_editor_property('default_value', unreal.LinearColor(*default))
        existing.append(p)
        added.append(name)

    if added:
        mpc.set_editor_property('vector_parameters', existing)
        save(mpc)

    if RECIPE is not None and RECIPE.get_editor_property('trample_collection') is None:
        RECIPE.set_editor_property('trample_collection', mpc)
        save(RECIPE)
        _log('recipe now points at %s' % TRAMPLE_MPC)
    _log('trample parameters ready%s' % (' (added %s)' % ', '.join(added) if added else ''))
    return mpc


def ensure_rustle_parameters():
    """Creates the rustle collection if absent and makes sure it carries a slot per disturber.

    A collection rather than instance parameters because UMobRustleSubsystem writes them at runtime
    and every plant near the same body has to agree about where that body is.
    """
    if EAL.does_asset_exist(RUSTLE_MPC):
        mpc = unreal.load_asset(RUSTLE_MPC)
    else:
        package, _, name = RUSTLE_MPC.rpartition('/')
        mpc = _tools().create_asset(name, package, unreal.MaterialParameterCollection,
                                    unreal.MaterialParameterCollectionFactoryNew())
    if mpc is None:
        raise RuntimeError('could not create %s' % RUSTLE_MPC)

    existing = list(mpc.get_editor_property('vector_parameters'))
    names = [str(p.get_editor_property('parameter_name')) for p in existing]
    added = []
    for i in range(RUSTLE_SLOTS):
        # A zero radius is a slot nobody is in, which the falloff already resolves to no offset.
        for name, default in ((RUSTLE_SPHERE_PARAM % i, (0.0, 0.0, 0.0, 0.0)),
                              (RUSTLE_PUSH_PARAM % i, (0.0, 0.0, 0.0, 0.0)),
                              (RUSTLE_TAIL_PARAM % i, (0.0, 0.0, 0.0, 0.0))):
            if name in names:
                continue
            p = unreal.CollectionVectorParameter()
            p.set_editor_property('parameter_name', name)
            p.set_editor_property('default_value', unreal.LinearColor(*default))
            existing.append(p)
            added.append(name)
    if SEEN_PARAM not in names:
        p = unreal.CollectionVectorParameter()
        p.set_editor_property('parameter_name', SEEN_PARAM)
        p.set_editor_property('default_value', unreal.LinearColor(0.0, 0.0, 0.0, 0.0))
        existing.append(p)
        added.append(SEEN_PARAM)

    if added:
        mpc.set_editor_property('vector_parameters', existing)
        save(mpc)

    if RECIPE is not None and RECIPE.get_editor_property('rustle_collection') is None:
        RECIPE.set_editor_property('rustle_collection', mpc)
        save(RECIPE)
        _log('recipe now points at %s' % RUSTLE_MPC)
    _log('rustle parameters ready%s' % (' (added %s)' % ', '.join(added) if added else ''))
    return mpc


# ---------------------------------------------------------------------------
# Master material
# ---------------------------------------------------------------------------

def _param_scalar(mat, name, default, group, x, y, sort=0, desc=None, enum=None):
    e = _expr(mat, unreal.MaterialExpressionScalarParameter, x, y)
    e.set_editor_property('parameter_name', name)
    e.set_editor_property('default_value', float(default))
    e.set_editor_property('group', group)
    e.set_editor_property('sort_priority', sort)
    if desc:
        e.set_editor_property('desc', desc)
    if enum:
        _set_enum_control(e, enum)
    return e


def _set_enum_control(param, enum_path):
    """Draws a scalar as a named combo box in the instance editor rather than asking for an index.

    Falls back to leaving it numeric rather than failing the build: the enum lives in a C++ module,
    and a project whose binaries are behind the scripts should still get a material.
    """
    obj = unreal.load_object(None, enum_path)
    if obj is None:
        unreal.log_warning('MobMaterials: %s did not resolve, leaving the scalar numeric.'
                           % enum_path)
        return
    try:
        param.set_editor_property('control_type',
                                  unreal.MaterialScalarParameterControlType.ENUMERATION)
        param.set_editor_property('enumeration', obj)
    except Exception as err:
        unreal.log_warning('MobMaterials: enum control unavailable (%s).' % err)


def _param_vector(mat, name, rgb, group, x, y, sort=0):
    e = _expr(mat, unreal.MaterialExpressionVectorParameter, x, y)
    e.set_editor_property('parameter_name', name)
    e.set_editor_property('default_value', unreal.LinearColor(rgb[0], rgb[1], rgb[2], 1.0))
    e.set_editor_property('group', group)
    e.set_editor_property('sort_priority', sort)
    return e


def _param_texture(mat, name, texture_path, group, x, y, sort=0, desc=None):
    e = _expr(mat, unreal.MaterialExpressionTextureObjectParameter, x, y)
    e.set_editor_property('parameter_name', name)
    e.set_editor_property('texture', unreal.load_asset(texture_path))
    e.set_editor_property('group', group)
    e.set_editor_property('sort_priority', sort)
    if desc:
        e.set_editor_property('desc', desc)
    return e


def _param_static_bool(mat, name, default, group, x, y, sort=0, desc=None):
    e = _expr(mat, unreal.MaterialExpressionStaticBoolParameter, x, y)
    e.set_editor_property('parameter_name', name)
    e.set_editor_property('default_value', bool(default))
    e.set_editor_property('group', group)
    e.set_editor_property('sort_priority', sort)
    if desc:
        e.set_editor_property('desc', desc)
    return e


def _fn_call(mat, function_path, x, y):
    e = _expr(mat, unreal.MaterialExpressionMaterialFunctionCall, x, y)
    e.set_editor_property('material_function', unreal.load_asset(function_path))
    return e


def _switch_param(mat, name, true_src, true_out, false_src, false_out, group, x, y, default=False,
                  desc=None, sort=0):
    """A StaticSwitchParameter. Several may share a name; they all follow one toggle on the instance."""
    sw = _expr(mat, unreal.MaterialExpressionStaticSwitchParameter, x, y)
    sw.set_editor_property('parameter_name', name)
    sw.set_editor_property('default_value', bool(default))
    sw.set_editor_property('group', group)
    sw.set_editor_property('sort_priority', sort)
    if desc:
        sw.set_editor_property('desc', desc)
    link(true_src, true_out, sw, 'True')
    link(false_src, false_out, sw, 'False')
    return sw


GROUP_GLOBAL = '00 - Global'
GROUP_BLEND = '10 - Blending'
GROUP_WETNESS = '30 - Wetness'
GROUP_SKY = '35 - Sky'

_CODE_SKY_REFLECTION = """
return MobSkyReflection(Panorama, PanoramaSampler, WorldNormal, CameraVector, Roughness, MaxMip,
                        SkyYaw, Strength);
"""
# The normal is the shading one, which two-sided flips on a back face, so the glass grazes the same
# way seen from inside.
_CODE_GLASS_OPACITY = """
float Facing = saturate(dot(normalize(Normal), CameraVector));
float Grazing = pow(max(1.0f - Facing, 1e-4f), max(Power, 0.01f));
return saturate(lerp(Opacity, GrazingOpacity, Grazing) * Fade);
"""

GROUP_ACCUM = '35 - Accumulation'
GROUP_TRAMPLE = '37 - Trample'
GROUP_VARIATION = '40 - Variation'
GROUP_PRIMITIVE = '05 - Per Instance'
GROUP_DETAIL = '45 - Detail'
GROUP_EMISSIVE = '50 - Emissive'
GROUP_DISTANCE = '60 - Distance'
GROUP_FOLIAGE = '70 - Foliage'
GROUP_GLASS = '75 - Glass'
GROUP_DEBUG = '90 - Debug'

_LAYER_GROUPS = ['01 - Layer 0', '02 - Layer 1', '03 - Layer 2']

EMISSIVE_ALPHA_DESC = (
    'Glows the base colour where its alpha is set, instead of reading EmissiveMask: the blended layer '
    'colour times the blended BaseColor alpha times EmissiveColor times EmissiveIntensity. Only read '
    'when bEmissive is on; EmissiveMask is then never sampled.\n\n'
    'A BaseColor with no alpha samples 1, so the whole surface glows. EmissiveColor still tints the '
    'result: set it white for the art\'s own colour.'
)

GLASS_OPACITY_DESC = 'Opacity looking straight through the glass.'

GLASS_GRAZING_DESC = (
    'Opacity at a grazing angle. Glass reflects more and lets less through towards its edges, which '
    'is most of what makes a pane read as glass rather than as a tint.'
)

GLASS_FRESNEL_DESC = 'How quickly opacity rises towards grazing. Higher keeps the rise to the edges.'

GLASS_FADE_DESC = (
    'Multiplies the whole opacity, grazing edge included. 1 is the glass as authored, 0 is gone.\n\n'
    'The scalar gameplay drives through a dynamic material instance to fade the glass out, for '
    'example the local pilot\'s own canopy.'
)

# Defaults the master hands each layer. Layer 1 and 2 tile a little differently out of the box so a
# freshly enabled layer is visible rather than a perfect copy of the base.
_LAYER_DEFAULTS = {
    'UVScale': [1.0, 1.0, 1.0],
    'UVRotation': [0.0, 0.0, 0.0],
    'UVOffsetU': [0.0, 0.0, 0.0],
    'UVOffsetV': [0.0, 0.0, 0.0],
    'TriplanarScale': [0.01, 0.01, 0.01],
    'TriplanarSharpness': [4.0, 4.0, 4.0],
    'TileBreakScale': [0.37, 0.41, 0.53],
    'TileBreakStart': [1500.0, 1500.0, 1500.0],
    'TileBreakFalloff': [4000.0, 4000.0, 4000.0],
    'TileBreakAmount': [0.7, 0.7, 0.7],
    'ParallaxAmount': [0.04, 0.04, 0.04],
    'ParallaxSteps': [16.0, 16.0, 16.0],
    'NormalIntensity': [1.0, 1.0, 1.0],
    'NormalFlipY': [0.0, 0.0, 0.0],
    'RoughnessMin': [0.0, 0.0, 0.0],
    'RoughnessMax': [1.0, 1.0, 1.0],
    'MetallicScale': [1.0, 1.0, 1.0],
    'TransmissionScale': [1.0, 1.0, 1.0],
    'CavityContrast': [1.0, 1.0, 1.0],
    'HeightBias': [0.0, 0.0, 0.0],
    'HueShift': [0.0, 0.0, 0.0],
    'Saturation': [1.0, 1.0, 1.0],
    'Value': [1.0, 1.0, 1.0],
    'Contrast': [1.0, 1.0, 1.0],
}


def _build_layer_block(mat, index, shared, x, y):
    """One layer: its three texture parameters, its controls and the layer function call."""
    layer = LAYERS[index]
    group = _LAYER_GROUPS[index]
    call = _fn_call(mat, FN_ROOT + '/MF_MobSurfaceLayer', x + 700, y)

    # The function input is CRM either way; the parameter is named for what this master reads out
    # of blue, so a foliage instance asks for the pack it actually wants.
    for pin, default_path, sort in (('BC', BASE_TEX_BC, 0), ('CRM', BASE_TEX_CRM, 1),
                                    ('NRM', BASE_TEX_NRM, 2)):
        param = 'CRT' if (pin == 'CRM' and FOLIAGE) else pin
        tex = _param_texture(mat, '%s_%s' % (layer, param), default_path, group, x,
                             y + 80 * sort, sort)
        link(tex, '', call, pin)

    link(shared['uv'], '', call, 'UV')
    link(shared['worldpos'], '', call, 'WorldPos')
    link(shared['worldnormal'], '', call, 'WorldNormal')
    link(_param_vector(mat, layer + '_Tint', (1.0, 1.0, 1.0), group, x, y + 250, 5), '', call, 'Tint')

    yy = y + 320
    for name, _in_type, _default, sort, _desc in _LAYER_CONTROLS:
        # A control for a feature the recipe left out would be a parameter that does nothing.
        if name.startswith('TileBreak') and not INCLUDE_TILE_BREAK:
            continue
        if name.startswith('Parallax') and not INCLUDE_PARALLAX:
            continue
        # Blue is one channel and each master reads it as one thing.
        if name == 'MetallicScale' and FOLIAGE:
            continue
        if name == 'TransmissionScale' and not FOLIAGE:
            continue
        value = _LAYER_DEFAULTS[name][index]
        link(_param_scalar(mat, '%s_%s' % (layer, name), value, group, x, yy, sort), '', call, name)
        yy += 50

    link(_param_static_bool(mat, layer + '_Triplanar', False, group, x, yy, 90), '', call, 'bTriplanar')
    link(shared['depth'], '', call, 'PixelDepth')
    link(shared['camera'], '', call, 'CameraVector')

    # A static bool function input has no usable default, so it is driven either way.
    if INCLUDE_TILE_BREAK:
        link(_param_static_bool(mat, layer + '_TileBreak', False, group, x, yy + 50, 91),
             '', call, 'bTileBreak')
    else:
        off = _expr(mat, unreal.MaterialExpressionStaticBool, x, yy + 50)
        off.set_editor_property('value', False)
        link(off, '', call, 'bTileBreak')

    if INCLUDE_PARALLAX:
        link(_param_static_bool(mat, layer + '_Parallax', False, group, x, yy + 100, 92),
             '', call, 'bParallax')
        link(_param_static_bool(mat, layer + '_ParallaxOcclusion', False, group, x, yy + 150, 93),
             '', call, 'bParallaxOcclusion')
    else:
        for pin in ('bParallax', 'bParallaxOcclusion'):
            off = _expr(mat, unreal.MaterialExpressionStaticBool, x, yy + 100)
            off.set_editor_property('value', False)
            link(off, '', call, pin)
    return call


def build_master_material():
    """M_MobSurface.

    Opaque and one-sided. Masked and two-sided are per-instance base property overrides rather
    than switches, so the common path pays nothing for them; note that r.EarlyZPass is 0 in this
    project, which makes masked geometry cost real overdraw.

    A glass master is translucent and two-sided instead, with opacity on a fresnel and no opacity
    mask. Everything else is the standard master.
    """
    mat = get_or_create_material(ROOT, 'M_' + MASTER_NAME)

    # Shading model, two-sidedness and blend mode are material properties, not switches, so a
    # foliage or glass master is a different material rather than a toggle on this one. That is the
    # right shape anyway: each wants different defaults the whole way down.
    if FOLIAGE:
        mat.set_editor_property('blend_mode', unreal.BlendMode.BLEND_MASKED)
        mat.set_editor_property('shading_model', unreal.MaterialShadingModel.MSM_TWO_SIDED_FOLIAGE)
        mat.set_editor_property('two_sided', True)

        # A leaf gets used as a particle and as an instance as readily as it gets planted. Without
        # the usage flag the material has no shader for that path and renders as flicker rather than
        # as an error.
        mat.set_editor_property('used_with_niagara_mesh_particles', True)
        mat.set_editor_property('used_with_niagara_sprites', True)
        mat.set_editor_property('used_with_instanced_static_meshes', True)
    elif GLASS:
        mat.set_editor_property('blend_mode', unreal.BlendMode.BLEND_TRANSLUCENT)
        mat.set_editor_property('shading_model', unreal.MaterialShadingModel.MSM_DEFAULT_LIT)

        # A canopy is seen from inside as much as from out.
        mat.set_editor_property('two_sided', True)

        # Lit per pixel with forward shading, so a light puts a specular highlight on the glass. The
        # volume modes are diffuse only, and glass is mostly specular.
        mat.set_editor_property('translucency_lighting_mode',
                                unreal.TranslucencyLightingMode.TLM_SURFACE_PER_PIXEL_LIGHTING)
    else:
        mat.set_editor_property('blend_mode', unreal.BlendMode.BLEND_OPAQUE)
        mat.set_editor_property('shading_model', unreal.MaterialShadingModel.MSM_DEFAULT_LIT)
        mat.set_editor_property('two_sided', False)

    # --- shared inputs ----------------------------------------------------
    uv = _expr(mat, unreal.MaterialExpressionTextureCoordinate, -3600, -1200)
    uv.set_editor_property('coordinate_index', 0)

    worldpos = _expr(mat, unreal.MaterialExpressionWorldPosition, -3600, -1140)
    worldnormal = _expr(mat, unreal.MaterialExpressionVertexNormalWS, -3600, -1080)
    objectpos = _expr(mat, unreal.MaterialExpressionObjectPositionWS, -3600, -1020)
    depth = _expr(mat, unreal.MaterialExpressionPixelDepth, -3600, -960)
    vcol = _expr(mat, unreal.MaterialExpressionVertexColor, -3600, -900)
    camera = _expr(mat, unreal.MaterialExpressionCameraVectorWS, -3600, -840)

    normal_z = _expr(mat, unreal.MaterialExpressionComponentMask, -3400, -1080)
    normal_z.set_editor_property('r', False)
    normal_z.set_editor_property('g', False)
    normal_z.set_editor_property('b', True)
    normal_z.set_editor_property('a', False)
    link(worldnormal, '', normal_z, '')

    shared = {'uv': uv, 'worldpos': worldpos, 'worldnormal': worldnormal, 'depth': depth,
              'camera': camera}

    # --- vertex paint -----------------------------------------------------
    # R and G are the two layer weights, B boosts wetness, A darkens. Black adds and white is
    # neutral on every channel: a mesh with no colour buffer gets white from the vertex factory,
    # so neutral has to be white or anything that reaches this material unpainted arrives as the
    # top layer, soaking wet, with nothing to say so. Alpha multiplies already, so it needs no
    # inversion to read that way.
    def paint(channel, param_name, default, y, sort, invert=True):
        fallback = _param_scalar(mat, param_name, default, GROUP_BLEND, -3400, y, sort)
        src, src_out = vcol, channel
        if invert:
            inv = _expr(mat, unreal.MaterialExpressionOneMinus, -3300, y)
            link(vcol, channel, inv, '')
            src, src_out = inv, ''
        return _switch_param(mat, 'bVertexPaint', src, src_out, fallback, '',
                             GROUP_BLEND, -3200, y, default=True)

    weight1 = paint('R', 'Layer1Weight', 0.0, -900, 0)
    weight2 = paint('G', 'Layer2Weight', 0.0, -850, 1)
    wet_paint = paint('B', 'WetnessPaint', 0.0, -800, 2)
    vertex_shade = paint('A', 'VertexShade', 1.0, -750, 3, invert=False)

    # --- layers -----------------------------------------------------------
    calls = []
    x = -3000
    y = -600
    for i in range(3):
        calls.append(_build_layer_block(mat, i, shared, x, y))
        y += 1500

    # --- blend ------------------------------------------------------------
    blend = _fn_call(mat, FN_ROOT + '/MF_MobLayerBlend3', -1600, -600)
    for i, call in enumerate(calls):
        for attr in _LAYER_OUTPUTS:
            link(call, attr, blend, attr + str(i))
    link(weight1, '', blend, 'Weight1')
    link(weight2, '', blend, 'Weight2')
    link(_param_scalar(mat, 'BlendContrast', 0.5, GROUP_BLEND, -1900, -600, 10), '', blend, 'Contrast')
    link(_param_scalar(mat, 'BlendHeightAmount', 0.5, GROUP_BLEND, -1900, -550, 11), '', blend, 'HeightAmount')
    link(_param_static_bool(mat, 'bLayer1', False, GROUP_BLEND, -1900, -500, 90), '', blend, 'bLayer1')
    link(_param_static_bool(mat, 'bLayer2', False, GROUP_BLEND, -1900, -450, 91), '', blend, 'bLayer2')

    # --- hook signals -----------------------------------------------------
    # What a project's own material functions may read and replace, carried down the chain so a
    # function spliced in at one point is seen by everything after it. See EMobMaterialHookPoint.
    sig = {'UV': (uv, ''), 'WorldPosition': (worldpos, ''), 'WorldNormal': (worldnormal, ''),
           'ObjectPosition': (objectpos, ''), 'PixelDepth': (depth, ''), 'VertexColor': (vcol, ''),
           'CameraVector': (camera, ''),
           'BaseColor': (blend, 'BaseColor'), 'Normal': (blend, 'Normal'),
           'Roughness': (blend, 'Roughness'), 'Metallic': (blend, 'Metallic'),
           'Cavity': (blend, 'Cavity'), 'Height': (blend, 'Height'),
           'Weights': (blend, 'Weights')}
    sig = mob_hooks.apply(mat, mob_hooks.LAYERS, sig, -1400, -1600)

    # --- colour variation -------------------------------------------------
    variation = _fn_call(mat, FN_ROOT + '/MF_MobColorVariation', -1100, -600)
    link(*sig['BaseColor'], variation, 'BaseColor')
    link(objectpos, '', variation, 'ObjectPos')
    link(worldpos, '', variation, 'WorldPos')
    link(_param_texture(mat, 'MacroNoiseTexture', BASE_TEX_NOISE, GROUP_VARIATION, -1400, -600, 0),
         '', variation, 'NoiseTexture')
    link(_param_vector(mat, 'MacroTintA', (1.0, 1.0, 1.0), GROUP_VARIATION, -1400, -520, 1),
         '', variation, 'TintA')
    link(_param_vector(mat, 'MacroTintB', (0.85, 0.88, 0.95), GROUP_VARIATION, -1400, -470, 2),
         '', variation, 'TintB')
    vy = -420
    for name, default, sort in (('HueRange', 8.0, 10), ('SaturationRange', 0.1, 11),
                                ('ValueRange', 0.1, 12), ('NoiseScale', 0.002, 20),
                                ('MacroTintAmount', 0.5, 21), ('MacroValueAmount', 0.25, 22)):
        link(_param_scalar(mat, 'Variation_' + name, default, GROUP_VARIATION, -1400, vy, sort),
             '', variation, name)
        vy += 50
    link(_param_static_bool(mat, 'bColorVariation', False, GROUP_VARIATION, -1400, vy, 90),
         '', variation, 'bEnabled')
    link(_param_static_bool(mat, 'bMacroVariation', False, GROUP_VARIATION, -1400, vy + 50, 91),
         '', variation, 'bMacro')

    # --- wetness ----------------------------------------------------------
    weather = _expr(mat, unreal.MaterialExpressionCollectionParameter, -900, -300)
    weather.set_editor_property('collection', unreal.load_asset(WEATHER_MPC))
    weather.set_editor_property('parameter_name', WEATHER_PARAM)

    # --- per-instance overrides -------------------------------------------
    # Sits between variation and wetness so an instance can be told to be wetter, and so its tint
    # multiplies whatever the layers and the variation already decided.
    colour_src, colour_out = variation, 'BaseColor'
    rough_src, rough_out = sig['Roughness']
    wet_local_src, wet_local_out = None, ''

    if INCLUDE_PRIMITIVE_DATA:
        # Custom primitive data is a flag on a parameter rather than a node of its own: the
        # parameter keeps its default when nothing sets the data, so an actor that was never told
        # anything looks like the instance says it should.
        tint = _param_vector(mat, 'PrimitiveTint', (1.0, 1.0, 1.0), GROUP_PRIMITIVE, -1250, -360, 0)
        tint.set_editor_property('use_custom_primitive_data', True)
        tint.set_editor_property('primitive_data_index', 0)

        rough_offset = _param_scalar(mat, 'PrimitiveRoughness', 0.0, GROUP_PRIMITIVE, -1250, -300, 1)
        rough_offset.set_editor_property('use_custom_primitive_data', True)
        rough_offset.set_editor_property('primitive_data_index', 4)

        wet_offset = _param_scalar(mat, 'PrimitiveWetness', 0.0, GROUP_PRIMITIVE, -1250, -250, 2)
        wet_offset.set_editor_property('use_custom_primitive_data', True)
        wet_offset.set_editor_property('primitive_data_index', 5)

        local_wet = _param_scalar(mat, 'Wetness_LocalAmount', 1.0, GROUP_WETNESS, -1250, -200, 0)

        prim = custom(mat, _CODE_PRIMITIVE, CMOT.CMOT_FLOAT3,
                      ['BaseColor', 'Roughness', 'Wetness', 'Tint', 'RoughnessOffset',
                       'WetnessOffset', 'TintAmount'],
                      [('OutRoughness', CMOT.CMOT_FLOAT1), ('OutWetness', CMOT.CMOT_FLOAT1)],
                      -950, -300, 'Per-instance overrides')
        link(variation, 'BaseColor', prim, 'BaseColor')
        link(*sig['Roughness'], prim, 'Roughness')
        link(local_wet, '', prim, 'Wetness')
        link(tint, '', prim, 'Tint')
        link(rough_offset, '', prim, 'RoughnessOffset')
        link(wet_offset, '', prim, 'WetnessOffset')
        link(_param_scalar(mat, 'PrimitiveTintAmount', 1.0, GROUP_PRIMITIVE, -1250, -150, 3),
             '', prim, 'TintAmount')

        sw_colour = _switch_param(mat, 'bPrimitiveData', prim, '', variation, 'BaseColor',
                                  GROUP_PRIMITIVE, -800, -360)
        sw_rough = _switch_param(mat, 'bPrimitiveData', prim, 'OutRoughness',
                                 sig['Roughness'][0], sig['Roughness'][1],
                                 GROUP_PRIMITIVE, -800, -300)
        sw_wet = _switch_param(mat, 'bPrimitiveData', prim, 'OutWetness', local_wet, '',
                               GROUP_PRIMITIVE, -800, -240)
        colour_src, colour_out = sw_colour, ''
        rough_src, rough_out = sw_rough, ''
        wet_local_src, wet_local_out = sw_wet, ''

    sig['BaseColor'] = (colour_src, colour_out)
    sig['Roughness'] = (rough_src, rough_out)
    sig = mob_hooks.apply(mat, mob_hooks.INSTANCE, sig, -750, -1600)
    colour_src, colour_out = sig['BaseColor']
    rough_src, rough_out = sig['Roughness']

    wet = _fn_call(mat, FN_ROOT + '/MF_MobSurfaceWetness', -600, -600)
    link(colour_src, colour_out, wet, 'BaseColor')
    link(*sig['Normal'], wet, 'Normal')
    link(rough_src, rough_out, wet, 'Roughness')
    link(_param_scalar(mat, 'Specular', 0.5, GROUP_GLOBAL, -900, -900, 0), '', wet, 'Specular')
    link(*sig['Cavity'], wet, 'Cavity')
    link(normal_z, '', wet, 'WorldNormalZ')
    link(weather, '', wet, 'Amount')
    link(wet_paint, '', wet, 'PaintWeight')
    wy = -250
    for name, default, sort in (('Darkening', 0.55, 20),
                                ('RoughnessTarget', 0.25, 21), ('NormalFlatten', 0.4, 22),
                                ('SpecularTarget', 0.5, 23), ('PorosityAmount', 1.0, 24),
                                ('PuddleDepth', 0.15, 30), ('PuddleRoughness', 0.05, 31),
                                ('PuddleFacing', 0.8, 32)):
        link(_param_scalar(mat, 'Wetness_' + name, default, GROUP_WETNESS, -900, wy, sort),
             '', wet, name)
        wy += 50
    if wet_local_src is not None:
        link(wet_local_src, wet_local_out, wet, 'LocalAmount')
    else:
        link(_param_scalar(mat, 'Wetness_LocalAmount', 1.0, GROUP_WETNESS, -900, wy, 0),
             '', wet, 'LocalAmount')
    link(_param_static_bool(mat, 'bWetness', False, GROUP_WETNESS, -900, wy, 90), '', wet, 'bEnabled')

    # --- rain ripples -----------------------------------------------------
    shaded_colour, shaded_colour_out = wet, 'BaseColor'
    shaded_normal, shaded_normal_out = wet, 'Normal'
    shaded_rough, shaded_rough_out = wet, 'Roughness'

    if INCLUDE_RIPPLES:
        rip_time = _expr(mat, unreal.MaterialExpressionTime, -500, 300)
        rip_uv = custom(mat, _CODE_RIPPLE_UV, CMOT.CMOT_FLOAT2,
                        ['UV', 'Time', 'Scale', 'Speed'], [('OutB', CMOT.CMOT_FLOAT2)],
                        -400, 300, 'Ripple coordinates')
        link(uv, '', rip_uv, 'UV')
        link(rip_time, '', rip_uv, 'Time')
        link(_param_scalar(mat, 'RippleScale', 12.0, GROUP_WETNESS, -600, 300, 40), '', rip_uv, 'Scale')
        link(_param_scalar(mat, 'RippleSpeed', 0.25, GROUP_WETNESS, -600, 350, 41), '', rip_uv, 'Speed')

        rip_tex = _param_texture(mat, 'RippleNormal', BASE_TEX_DETAIL, GROUP_WETNESS, -600, 400, 42)
        rip_a = _expr(mat, unreal.MaterialExpressionTextureSample, -250, 260)
        rip_b = _expr(mat, unreal.MaterialExpressionTextureSample, -250, 360)
        for node, src, out in ((rip_a, rip_uv, ''), (rip_b, rip_uv, 'OutB')):
            node.set_editor_property('sampler_source',
                                     unreal.SamplerSourceMode.SSM_WRAP_WORLD_GROUP_SETTINGS)
            node.set_editor_property('sampler_type', ST.SAMPLERTYPE_NORMAL)
            node.set_editor_property('automatic_view_mip_bias', False)
            link(rip_tex, '', node, 'Tex')
            link(src, out, node, 'UVs')

        ripples = custom(mat, _CODE_RIPPLES, CMOT.CMOT_FLOAT3,
                         ['Normal', 'RippleA', 'RippleB', 'Puddle', 'Strength'], [],
                         -100, 300, 'Rain ripples')
        link(wet, 'Normal', ripples, 'Normal')
        link(rip_a, 'RGB', ripples, 'RippleA')
        link(rip_b, 'RGB', ripples, 'RippleB')
        link(wet, 'Puddle', ripples, 'Puddle')
        link(_param_scalar(mat, 'RippleStrength', 0.6, GROUP_WETNESS, -600, 450, 43),
             '', ripples, 'Strength')

        sw = _switch_param(mat, 'bRipples', ripples, '', wet, 'Normal', GROUP_WETNESS, 50, 300)
        shaded_normal, shaded_normal_out = sw, ''

    # --- trample ----------------------------------------------------------
    # Read here and applied after accumulation. A print through snow has to be a dent in the snow,
    # and a covering laid over it afterwards would flatten the dent straight back out.
    trample = None
    trample_mask = None
    if INCLUDE_TRAMPLE:
        collection = unreal.load_asset(TRAMPLE_MPC)
        bounds = {}
        for i, param in enumerate((TRAMPLE_CENTRE_PARAM, TRAMPLE_EXTENT_PARAM)):
            node = _expr(mat, unreal.MaterialExpressionCollectionParameter, -900, 900 + 60 * i)
            node.set_editor_property('collection', collection)
            node.set_editor_property('parameter_name', param)
            mask3 = _expr(mat, unreal.MaterialExpressionComponentMask, -750, 900 + 60 * i)
            for channel, on in (('r', True), ('g', True), ('b', True), ('a', False)):
                mask3.set_editor_property(channel, on)
            link(node, '', mask3, '')
            bounds[param] = mask3

        trample_uv = custom(mat, _CODE_TRAMPLE_UV, CMOT.CMOT_FLOAT2,
                            ['WorldPos', 'Centre', 'Extent'],
                            [('OutAlongX', CMOT.CMOT_FLOAT2), ('OutAlongY', CMOT.CMOT_FLOAT2),
                             ('OutInside', CMOT.CMOT_FLOAT1)],
                            -600, 900, 'Trample coordinates')
        link(worldpos, '', trample_uv, 'WorldPos')
        link(bounds[TRAMPLE_CENTRE_PARAM], '', trample_uv, 'Centre')
        link(bounds[TRAMPLE_EXTENT_PARAM], '', trample_uv, 'Extent')

        trample_tex = _param_texture(mat, 'TrampleMask', BASE_TEX_NOISE, GROUP_TRAMPLE, -900, 1020, 0)
        taps = []
        for i, uv_out in enumerate(('', 'OutAlongX', 'OutAlongY')):
            # Clamp rather than wrap: the mask is a window onto the world, and a wrapped one would
            # repeat the far side of the volume along its edge.
            s = _expr(mat, unreal.MaterialExpressionTextureSample, -350, 900 + 90 * i)
            s.set_editor_property('sampler_source',
                                  unreal.SamplerSourceMode.SSM_CLAMP_WORLD_GROUP_SETTINGS)
            s.set_editor_property('sampler_type', ST.SAMPLERTYPE_MASKS)
            s.set_editor_property('automatic_view_mip_bias', False)
            link(trample_tex, '', s, 'Tex')
            link(trample_uv, uv_out, s, 'UVs')
            taps.append(s)

        trample = custom(mat, _CODE_TRAMPLE_READ, CMOT.CMOT_FLOAT1,
                         ['Centre', 'AlongX', 'AlongY', 'Inside', 'Depth', 'Extent'],
                         [('OutGradient', CMOT.CMOT_FLOAT2)], -100, 900, 'Trample depth')
        for pin, tap_node in zip(('Centre', 'AlongX', 'AlongY'), taps):
            link(tap_node, 'R', trample, pin)
        link(trample_uv, 'OutInside', trample, 'Inside')
        link(bounds[TRAMPLE_EXTENT_PARAM], '', trample, 'Extent')
        link(_param_scalar(mat, 'Trample_Depth', 1.0, GROUP_TRAMPLE, -900, 1080, 1,
                           desc='Scales what the render target holds into how deep a print reads'),
             '', trample, 'Depth')

        zero = _expr(mat, unreal.MaterialExpressionConstant, -100, 1050)
        zero.set_editor_property('r', 0.0)
        trample_mask = _switch_param(mat, 'bTrample', trample, '', zero, '', GROUP_TRAMPLE, 50, 900)

    # --- accumulation -----------------------------------------------------
    if INCLUDE_ACCUMULATION:
        acc = custom(mat, _CODE_ACCUMULATION, CMOT.CMOT_FLOAT3,
                     ['BaseColor', 'Normal', 'Roughness', 'WorldNormalZ', 'Cavity', 'Noise',
                      'Colour', 'CoverRoughness', 'Amount', 'Facing', 'CavityBias', 'NoiseAmount',
                      'Trample', 'TrampleErase'],
                     [('OutNormal', CMOT.CMOT_FLOAT3), ('OutRoughness', CMOT.CMOT_FLOAT1),
                      ('OutMask', CMOT.CMOT_FLOAT1)],
                     -100, 600, 'Accumulation')
        if trample_mask is None:
            trample_mask = _expr(mat, unreal.MaterialExpressionConstant, -300, 1050)
            trample_mask.set_editor_property('r', 0.0)
        link(trample_mask, '', acc, 'Trample')
        link(_param_scalar(mat, 'Accumulation_TrampleErase', 1.0, GROUP_ACCUM, -600, 1060, 7,
                           desc='How completely a footprint clears the covering'),
             '', acc, 'TrampleErase')
        link(shaded_colour, shaded_colour_out, acc, 'BaseColor')
        link(shaded_normal, shaded_normal_out, acc, 'Normal')
        link(shaded_rough, shaded_rough_out, acc, 'Roughness')
        link(normal_z, '', acc, 'WorldNormalZ')
        link(*sig['Cavity'], acc, 'Cavity')
        link(_param_scalar(mat, 'Accumulation_Noise', 0.5, GROUP_ACCUM, -600, 700, 5),
             '', acc, 'Noise')
        link(_param_vector(mat, 'Accumulation_Colour', (0.86, 0.89, 0.94), GROUP_ACCUM, -600, 600, 0),
             '', acc, 'Colour')
        # How much has fallen is weather, so it comes from the collection and every material
        # follows one number. The local amount is what lets a sheltered surface opt out.
        fallen = _expr(mat, unreal.MaterialExpressionCollectionParameter, -600, 940)
        fallen.set_editor_property('collection', unreal.load_asset(WEATHER_MPC))
        fallen.set_editor_property('parameter_name', SNOW_PARAM)
        acc_local = _param_scalar(mat, 'Accumulation_LocalAmount', 1.0, GROUP_ACCUM, -600, 990, 1,
                                  desc='Scales the global fall. 0 opts this instance out entirely')
        acc_amount = _expr(mat, unreal.MaterialExpressionMultiply, -350, 940)
        link(fallen, '', acc_amount, 'A')
        link(acc_local, '', acc_amount, 'B')
        link(acc_amount, '', acc, 'Amount')

        for nm, dv, so in (('Facing', 0.55, 2), ('CavityBias', 0.35, 3),
                           ('NoiseAmount', 0.4, 4), ('CoverRoughness', 0.85, 6)):
            link(_param_scalar(mat, 'Accumulation_' + nm, dv, GROUP_ACCUM, -600, 750 + so * 50, so),
                 '', acc, nm)

        sw_c = _switch_param(mat, 'bAccumulation', acc, '', shaded_colour, shaded_colour_out,
                             GROUP_ACCUM, 100, 600)
        sw_n = _switch_param(mat, 'bAccumulation', acc, 'OutNormal', shaded_normal, shaded_normal_out,
                             GROUP_ACCUM, 100, 660)
        sw_r = _switch_param(mat, 'bAccumulation', acc, 'OutRoughness', shaded_rough, shaded_rough_out,
                             GROUP_ACCUM, 100, 720)
        shaded_colour, shaded_colour_out = sw_c, ''
        shaded_normal, shaded_normal_out = sw_n, ''
        shaded_rough, shaded_rough_out = sw_r, ''

    if INCLUDE_TRAMPLE:
        applied = custom(mat, _CODE_TRAMPLE_APPLY, CMOT.CMOT_FLOAT3,
                         ['BaseColor', 'Normal', 'Roughness', 'Mask', 'Gradient',
                          'Darkening', 'RoughnessTarget', 'NormalStrength'],
                         [('OutNormal', CMOT.CMOT_FLOAT3), ('OutRoughness', CMOT.CMOT_FLOAT1)],
                         200, 900, 'Trample')
        link(shaded_colour, shaded_colour_out, applied, 'BaseColor')
        link(shaded_normal, shaded_normal_out, applied, 'Normal')
        link(shaded_rough, shaded_rough_out, applied, 'Roughness')
        link(trample, '', applied, 'Mask')
        link(trample, 'OutGradient', applied, 'Gradient')
        for nm, dv, so in (('Darkening', 0.7, 2), ('RoughnessTarget', 0.35, 3),
                           ('NormalStrength', 1.0, 4)):
            link(_param_scalar(mat, 'Trample_' + nm, dv, GROUP_TRAMPLE, -100, 1100 + so * 50, so),
                 '', applied, nm)

        # Switched here rather than around the taps: a static switch takes its dead branch with it,
        # so an instance with trample off compiles none of the three.
        shaded_colour = _switch_param(mat, 'bTrample', applied, '', shaded_colour,
                                      shaded_colour_out, GROUP_TRAMPLE, 400, 900)
        shaded_normal = _switch_param(mat, 'bTrample', applied, 'OutNormal', shaded_normal,
                                      shaded_normal_out, GROUP_TRAMPLE, 400, 960)
        shaded_rough = _switch_param(mat, 'bTrample', applied, 'OutRoughness', shaded_rough,
                                     shaded_rough_out, GROUP_TRAMPLE, 400, 1020)
        shaded_colour_out = shaded_normal_out = shaded_rough_out = ''

    # --- weather hooks ----------------------------------------------------
    sig['BaseColor'] = (shaded_colour, shaded_colour_out)
    sig['Normal'] = (shaded_normal, shaded_normal_out)
    sig['Roughness'] = (shaded_rough, shaded_rough_out)
    sig['Specular'] = (wet, 'Specular')
    sig['Wetness'] = (wet, 'Mask')
    sig['Puddle'] = (wet, 'Puddle')
    sig = mob_hooks.apply(mat, mob_hooks.WEATHER, sig, 500, 1400)
    shaded_colour, shaded_colour_out = sig['BaseColor']
    shaded_normal, shaded_normal_out = sig['Normal']
    shaded_rough, shaded_rough_out = sig['Roughness']

    # --- finalise ---------------------------------------------------------
    final = _fn_call(mat, FN_ROOT + '/MF_MobSurfaceFinalise', 0, -600)
    link(shaded_colour, shaded_colour_out, final, 'BaseColor')
    link(shaded_normal, shaded_normal_out, final, 'Normal')
    link(shaded_rough, shaded_rough_out, final, 'Roughness')
    link(*sig['Specular'], final, 'Specular')
    link(*sig['Cavity'], final, 'Cavity')
    link(vertex_shade, '', final, 'VertexShade')
    link(depth, '', final, 'PixelDepth')

    # A static bool function input has no usable default, so it has to be driven either way: a
    # parameter when the feature is in, a constant false when the recipe left it out.
    if not INCLUDE_DETAIL:
        off = _expr(mat, unreal.MaterialExpressionStaticBool, -600, 420)
        off.set_editor_property('value', False)
        link(off, '', final, 'bDetail')
    else:
        detail_uv = MEL.create_material_expression(mat, unreal.MaterialExpressionMultiply, -300, 500)
        link(uv, '', detail_uv, 'A')
        link(_param_scalar(mat, 'DetailScale', 8.0, GROUP_DETAIL, -600, 500, 1), '', detail_uv, 'B')
        link(detail_uv, '', final, 'DetailUV')
        link(_param_texture(mat, 'DetailNormal', BASE_TEX_DETAIL, GROUP_DETAIL, -600, 420, 0),
             '', final, 'DetailTexture')
        link(_param_scalar(mat, 'DetailStrength', 0.5, GROUP_DETAIL, -600, 560, 2),
             '', final, 'DetailStrength')
        link(_param_static_bool(mat, 'bDetail', False, GROUP_DETAIL, -600, 610, 90),
             '', final, 'bDetail')
    fy = -600
    for name, default, group, sort in (('CavityColorAmount', 0.5, GROUP_GLOBAL, 10),
                                       ('CavitySpecularAmount', 0.5, GROUP_GLOBAL, 11),
                                       ('VertexShadeAmount', 1.0, GROUP_GLOBAL, 12),
                                       ('FadeStart', 2000.0, GROUP_DISTANCE, 20),
                                       ('FadeLength', 6000.0, GROUP_DISTANCE, 21),
                                       ('DistanceNormalFlatten', 0.6, GROUP_DISTANCE, 22),
                                       ('DistanceRoughnessFloor', 0.4, GROUP_DISTANCE, 23)):
        link(_param_scalar(mat, name, default, group, -300, fy, sort), '', final, name)
        fy += 50

    # --- emissive ---------------------------------------------------------
    emissive = _fn_call(mat, FN_ROOT + '/MF_MobSurfaceEmissive', 0, 200)
    link(_param_texture(mat, 'EmissiveMask', BASE_TEX_EMISSIVE, GROUP_EMISSIVE, -300, 200, 0,
                        desc='White where it glows. Not sampled when bEmissiveFromBaseColorAlpha is on.'),
         '', emissive, 'MaskTexture')
    link(uv, '', emissive, 'UV')
    link(_param_vector(mat, 'EmissiveColor', (1.0, 0.85, 0.6), GROUP_EMISSIVE, -300, 280, 1),
         '', emissive, 'Color')
    link(_param_scalar(mat, 'EmissiveIntensity', 1.0, GROUP_EMISSIVE, -300, 330, 2),
         '', emissive, 'Intensity')
    link(_param_static_bool(mat, 'bEmissive', False, GROUP_EMISSIVE, -300, 380, 90),
         '', emissive, 'bEnabled')
    link(blend, 'BaseColor', emissive, 'BaseColor')
    link(blend, 'Alpha', emissive, 'Alpha')
    link(_param_static_bool(mat, 'bEmissiveFromBaseColorAlpha', False, GROUP_EMISSIVE, -300, 430, 91,
                            desc=EMISSIVE_ALPHA_DESC),
         '', emissive, 'bFromBaseColorAlpha')

    # --- shading hooks ----------------------------------------------------
    sig['BaseColor'] = (final, 'BaseColor')
    sig['Normal'] = (final, 'Normal')
    sig['Roughness'] = (final, 'Roughness')
    sig['Specular'] = (final, 'Specular')
    sig = mob_hooks.apply(mat, mob_hooks.SHADING, sig, 500, -1600)

    # --- opacity mask -----------------------------------------------------
    # Only compiled when an instance overrides the blend mode to Masked, so this needs no switch of
    # its own; an opaque instance never reads the pin. Glass is translucent and has no mask.
    mask_tex = None
    if not GLASS:
        mask_tex = _expr(mat, unreal.MaterialExpressionTextureSampleParameter2D, 0, 600)
        mask_tex.set_editor_property('parameter_name', 'OpacityMask')
        mask_tex.set_editor_property('texture', unreal.load_asset(BASE_TEX_MASK))
        mask_tex.set_editor_property('sampler_source',
                                     unreal.SamplerSourceMode.SSM_WRAP_WORLD_GROUP_SETTINGS)
        mask_tex.set_editor_property('sampler_type', ST.SAMPLERTYPE_COLOR)
        mask_tex.set_editor_property('group', GROUP_GLOBAL)
        link(uv, '', mask_tex, 'UVs')

    # --- glass ------------------------------------------------------------
    glass_opacity = None
    if GLASS:
        glass_opacity = custom(mat, _CODE_GLASS_OPACITY, CMOT.CMOT_FLOAT1,
                               ['Normal', 'CameraVector', 'Opacity', 'GrazingOpacity', 'Power',
                                'Fade'],
                               [], 300, 600, 'Glass opacity')
        link(_expr(mat, unreal.MaterialExpressionPixelNormalWS, 0, 600), '', glass_opacity, 'Normal')
        link(camera, '', glass_opacity, 'CameraVector')
        for name, pin, default, sort, desc in (
                ('Opacity', 'Opacity', 0.12, 0, GLASS_OPACITY_DESC),
                ('GrazingOpacity', 'GrazingOpacity', 0.6, 1, GLASS_GRAZING_DESC),
                ('FresnelExponent', 'Power', 4.0, 2, GLASS_FRESNEL_DESC),
                ('Fade', 'Fade', 1.0, 3, GLASS_FADE_DESC)):
            link(_param_scalar(mat, name, default, GROUP_GLASS, 0, 650 + sort * 50, sort, desc=desc),
                 '', glass_opacity, pin)

    # --- foliage ----------------------------------------------------------
    # Only a foliage master moves its vertices on its own. A hook may still displace either kind.
    wind_wpo = None
    if FOLIAGE:
        time_node = _expr(mat, unreal.MaterialExpressionTime, -1000, 1200)
        wind = custom(mat, _CODE_WIND, CMOT.CMOT_FLOAT3,
                      ['WorldPos', 'Pivot', 'Wind', 'Time', 'Strength', 'Speed',
                       'FlutterStrength', 'FlutterSpeed', 'GustSize', 'Height', 'Weight', 'Vary'],
                      [], -500, 1200, 'Wind')
        link(worldpos, '', wind, 'WorldPos')
        # Object position is the bounds centre, halfway up a plant that isn't instanced
        link(_fn_call(mat, '/Engine/Functions/Engine_MaterialFunctions02/WorldPositionOffset/ObjectPivotPoint',
                      -1000, 1130), '', wind, 'Pivot')
        link(time_node, '', wind, 'Time')
        blowing = _expr(mat, unreal.MaterialExpressionCollectionParameter, -1000, 1000)
        blowing.set_editor_property('collection', unreal.load_asset(WEATHER_MPC))
        blowing.set_editor_property('parameter_name', WIND_PARAM)
        link(blowing, '', wind, 'Wind')
        for name, default, sort in (('WindStrength', 6.0, 1), ('WindSpeed', 1.2, 2),
                                    ('WindFlutterStrength', 2.5, 3), ('WindFlutterSpeed', 5.0, 4),
                                    ('WindGustSize', 1200.0, 5), ('WindHeight', 100.0, 6)):
            link(_param_scalar(mat, name, default, GROUP_FOLIAGE, -1000, 1050 + sort * 50, sort),
                 '', wind, name.replace('Wind', ''))
        # Painted red is the sway weight; unpainted white already means the tips move most.
        link(vcol, 'R', wind, 'Weight')
        link(vcol, 'G', wind, 'Vary')

        gate = _switch_param(mat, 'bWind', wind, '',
                             _expr(mat, unreal.MaterialExpressionConstant3Vector, -500, 1320),
                             '', GROUP_FOLIAGE, -300, 1200)

        wpo, wpo_out = gate, ''
        if INCLUDE_RUSTLE:
            rustle_collection = unreal.load_asset(RUSTLE_MPC)
            rustle_inputs = []
            for i in range(RUSTLE_SLOTS):
                for pin, param in (('Sphere%d' % i, RUSTLE_SPHERE_PARAM % i),
                                   ('Push%d' % i, RUSTLE_PUSH_PARAM % i),
                                   ('Tail%d' % i, RUSTLE_TAIL_PARAM % i)):
                    node = _expr(mat, unreal.MaterialExpressionCollectionParameter,
                                 -1200, 1900 + 60 * len(rustle_inputs))
                    node.set_editor_property('collection', rustle_collection)
                    node.set_editor_property('parameter_name', param)
                    rustle_inputs.append((pin, node))

            rustle = custom(mat, _CODE_RUSTLE, CMOT.CMOT_FLOAT3,
                            ['WorldPos', 'Pivot', 'Weight', 'Time', 'Bend', 'Wobble',
                             'Frequency', 'Damping', 'MaskFalloff']
                            + [name for name, _ in rustle_inputs],
                            [], -600, 1900, 'Rustle')
            link(worldpos, '', rustle, 'WorldPos')
            link(vcol, 'R', rustle, 'Weight')
            link(time_node, '', rustle, 'Time')

            # Where the plant swings about. The instance's own pivot for a clump that moves as one,
            # or the baked per-leaf pivot for anything whose leaves should move separately. Object
            # position is neither: it is the bounds centre, halfway up the plant.
            object_pivot = _fn_call(
                mat, '/Engine/Functions/Engine_MaterialFunctions02/WorldPositionOffset/ObjectPivotPoint',
                -1200, 1700)

            leaf_pivot = custom(mat, _CODE_LEAF_PIVOT, CMOT.CMOT_FLOAT3, ['PivotXY', 'PivotZW'],
                                [], -900, 1620, 'Baked leaf pivot')
            for pin, channel in (('PivotXY', RUSTLE_PIVOT_UV), ('PivotZW', RUSTLE_PIVOT_UV + 1)):
                coord = _expr(mat, unreal.MaterialExpressionTextureCoordinate, -1200, 1560 + 40 * channel)
                coord.set_editor_property('coordinate_index', channel)
                link(coord, '', leaf_pivot, pin)

            # Baked local, so it survives whatever transform the instance is placed with.
            leaf_pivot_ws = _expr(mat, unreal.MaterialExpressionTransformPosition, -750, 1620)
            leaf_pivot_ws.set_editor_property(
                'transform_source_type',
                unreal.MaterialPositionTransformSource.TRANSFORMPOSSOURCE_LOCAL)
            leaf_pivot_ws.set_editor_property(
                'transform_type', unreal.MaterialPositionTransformSource.TRANSFORMPOSSOURCE_WORLD)
            link(leaf_pivot, '', leaf_pivot_ws, '')

            link(_switch_param(mat, 'bRustlePerLeafPivot', leaf_pivot_ws, '', object_pivot, '',
                               GROUP_FOLIAGE, -600, 1680, desc=RUSTLE_PER_LEAF_DESC),
                 '', rustle, 'Pivot')

            for name, default, sort, desc in (
                    ('RustleBend', 24.0, 20, RUSTLE_BEND_DESC),
                    ('RustleWobble', 12.0, 21, RUSTLE_WOBBLE_DESC),
                    ('RustleFrequency', 7.0, 22, RUSTLE_FREQUENCY_DESC),
                    ('RustleDamping', 0.8, 23, RUSTLE_DAMPING_DESC),
                    ('RustleMaskFalloff', 1.0, 24, RUSTLE_MASK_DESC)):
                link(_param_scalar(mat, name, default, GROUP_FOLIAGE, -1200, 1650 + sort * 30, sort,
                                   desc=desc), '', rustle, name.replace('Rustle', ''))
            for name, node in rustle_inputs:
                link(node, '', rustle, name)

            rustle_gate = _switch_param(
                mat, 'bRustle', rustle, '',
                _expr(mat, unreal.MaterialExpressionConstant3Vector, -400, 2020),
                '', GROUP_FOLIAGE, -400, 1900, desc=RUSTLE_DESC)

            wpo = _expr(mat, unreal.MaterialExpressionAdd, -150, 1550)
            wpo_out = ''
            link(gate, '', wpo, 'A')
            link(rustle_gate, '', wpo, 'B')

            see_through = custom(mat, _CODE_SEE_THROUGH, CMOT.CMOT_FLOAT3,
                                 ['WorldPos', 'Moved', 'Pivot', 'Camera', 'Seen', 'Soft'],
                                 [], 0, 1700, 'See through')
            seen = _expr(mat, unreal.MaterialExpressionCollectionParameter, -300, 1750)
            seen.set_editor_property('collection', rustle_collection)
            seen.set_editor_property('parameter_name', SEEN_PARAM)
            link(worldpos, '', see_through, 'WorldPos')
            link(wpo, '', see_through, 'Moved')
            link(leaf_pivot_ws, '', see_through, 'Pivot')
            link(_expr(mat, unreal.MaterialExpressionCameraPositionWS, -300, 1700), '', see_through, 'Camera')
            link(seen, '', see_through, 'Seen')
            link(_param_scalar(mat, 'SeeThroughSoftness', 90.0, GROUP_FOLIAGE, -300, 1850, 25,
                               desc='How far past the hole leaves are still shrinking, in cm.'),
                 '', see_through, 'Soft')
            shrunk = _expr(mat, unreal.MaterialExpressionAdd, 150, 1600)
            link(wpo, '', shrunk, 'A')
            link(see_through, '', shrunk, 'B')
            wpo = _switch_param(mat, 'bSeeThrough', shrunk, '', wpo, '', GROUP_FOLIAGE, 300, 1550,
                                desc=SEE_THROUGH_DESC)

        wind_wpo = (wpo, wpo_out)

        # Two-sided foliage reads this as the colour of light coming through a leaf.
        sss_color = _param_vector(mat, 'SubsurfaceColor', (0.15, 0.35, 0.08), GROUP_FOLIAGE,
                                  -1000, 1300, 10)
        sss_amount = _param_scalar(mat, 'TransmissionAmount', 1.0, GROUP_FOLIAGE, -1000, 1350, 11,
                                   desc=TRANSMISSION_AMOUNT_DESC)

        even = _expr(mat, unreal.MaterialExpressionConstant, -700, 1450)
        even.set_editor_property('r', 1.0)
        mask = _switch_param(mat, 'bTransmissionMap', blend, 'Transmission', even, '',
                             GROUP_FOLIAGE, -500, 1400, desc=TRANSMISSION_MAP_DESC)

        sss = custom(mat, _CODE_TRANSMISSION, CMOT.CMOT_FLOAT3, ['Color', 'Mask', 'Amount'], [],
                     -300, 1400, 'Transmission')
        link(sss_color, '', sss, 'Color')
        link(mask, '', sss, 'Mask')
        link(sss_amount, '', sss, 'Amount')

        MEL.connect_material_property(sss, '', MP.MP_SUBSURFACE_COLOR)

    # --- world position offset hooks --------------------------------------
    # Added rather than replacing, so a project's own displacement stacks with the wind instead of
    # taking a foliage master's movement away with it.
    hooked = mob_hooks.apply(mat, mob_hooks.WPO, sig, 700, 2400).get('WorldPositionOffset')
    if hooked is not None and wind_wpo is not None:
        total = _expr(mat, unreal.MaterialExpressionAdd, 900, 2400)
        link(wind_wpo[0], wind_wpo[1], total, 'A')
        link(hooked[0], hooked[1], total, 'B')
        hooked = (total, '')
    offset = hooked or wind_wpo
    if offset is not None:
        MEL.connect_material_property(offset[0], offset[1], MP.MP_WORLD_POSITION_OFFSET)

    # --- debug ------------------------------------------------------------
    base_src, base_out = sig['BaseColor']
    emissive_src, emissive_out = emissive, 'Emissive'

    if INCLUDE_DEBUG:
        dbg = custom(mat, _CODE_DEBUG, CMOT.CMOT_FLOAT3,
                     ['Mode', 'Weights', 'Cavity', 'Normal', 'Wetness', 'Height', 'VertexColour',
                      'Trample', 'Accumulation', 'Transmission', 'Exposure'],
                     [], 300, 800, 'Debug view')
        link(_param_scalar(mat, 'DebugMode', 1.0, GROUP_DEBUG, 0, 800, 1,
                           desc=DEBUG_MODE_DESC, enum=DEBUG_ENUM), '', dbg, 'Mode')
        link(_param_scalar(mat, 'DebugExposure', 1.0, GROUP_DEBUG, 0, 850, 2,
                           desc=DEBUG_EXPOSURE_DESC), '', dbg, 'Exposure')
        link(blend, 'Weights', dbg, 'Weights')
        link(blend, 'Cavity', dbg, 'Cavity')
        link(blend, 'Normal', dbg, 'Normal')
        link(wet, 'Mask', dbg, 'Wetness')
        link(blend, 'Height', dbg, 'Height')
        link(vcol, '', dbg, 'VertexColour')

        for pin, src, out in (('Trample', trample_mask, ''),
                              ('Accumulation', acc if INCLUDE_ACCUMULATION else None, 'OutMask'),
                              ('Transmission', blend if FOLIAGE else None, 'Transmission')):
            if src is None:
                src, out = _expr(mat, unreal.MaterialExpressionConstant, 0, 950), ''
                src.set_editor_property('r', 0.0)
            link(src, out, dbg, pin)

        black = _expr(mat, unreal.MaterialExpressionConstant3Vector, 0, 900)
        black.set_editor_property('constant', unreal.LinearColor(0.0, 0.0, 0.0, 1.0))

        # Sent to emissive and the base colour blacked out, so what you see is the value itself
        # rather than the value times whatever the light happened to be doing.
        base_src = _switch_param(mat, 'bDebug', black, '', sig['BaseColor'][0],
                                 sig['BaseColor'][1], GROUP_DEBUG, 500, 900,
                                 desc=DEBUG_SWITCH_DESC)
        base_out = ''
        emissive_src = _switch_param(mat, 'bDebug', dbg, '', emissive, 'Emissive', GROUP_DEBUG,
                                     500, 800, desc=DEBUG_SWITCH_DESC)
        emissive_out = ''

    # --- sky reflection ---------------------------------------------------
    # Off by default. On, a surface reflects the same panorama an unlit character does, which is the
    # only way the two agree: a wall reflecting a captured probe beside a character reflecting the
    # sky is a mismatch nothing on screen explains.
    sky_pano = _param_texture(mat, 'SkyPanorama', BASE_TEX_BC, GROUP_SKY, -1250, 1400, 0)
    sky_pano.set_editor_property('sampler_type', ST.SAMPLERTYPE_LINEAR_COLOR)
    sky_yaw = _expr(mat, unreal.MaterialExpressionCollectionParameter, -1250, 1460)
    sky_yaw.set_editor_property('collection', unreal.load_asset(WEATHER_MPC))
    sky_yaw.set_editor_property('parameter_name', SKY_YAW_PARAM)

    sky = custom(mat, _CODE_SKY_REFLECTION, CMOT.CMOT_FLOAT3,
                 ['Panorama', 'WorldNormal', 'CameraVector', 'Roughness', 'MaxMip', 'SkyYaw',
                  'Strength'],
                 [], -950, 1400, 'One panorama tap, the sky a character reflects.')
    link(sky_pano, '', sky, 'Panorama')
    link(_expr(mat, unreal.MaterialExpressionPixelNormalWS, -1250, 1520), '', sky, 'WorldNormal')
    link(_expr(mat, unreal.MaterialExpressionCameraVectorWS, -1250, 1580), '', sky, 'CameraVector')
    link(*sig['Roughness'], sky, 'Roughness')
    link(_param_scalar(mat, 'SkyMaxMip', 8.0, GROUP_SKY, -1250, 1640, 1), '', sky, 'MaxMip')
    link(sky_yaw, '', sky, 'SkyYaw')
    link(_param_scalar(mat, 'SkyStrength', 1.0, GROUP_SKY, -1250, 1700, 2), '', sky, 'Strength')

    sky_added = _expr(mat, unreal.MaterialExpressionAdd, -700, 1400)
    link(emissive_src, emissive_out, sky_added, 'A')
    link(sky, '', sky_added, 'B')

    emissive_src = _switch_param(mat, 'bSkyReflection', sky_added, '', emissive_src, emissive_out,
                                 GROUP_SKY, -500, 1400, default=False, sort=90,
                                 desc='Reflect the sky the characters reflect. Off, none of this '
                                      'compiles and the surface costs what it did before.')
    emissive_out = ''

    # Separate from the switch above, because a project may want both responses: the engine's for
    # the captures it has placed, and this for the sky. On by default when the reflection is on,
    # since counting the sky twice is the mistake worth defaulting away from.
    zero_spec = _expr(mat, unreal.MaterialExpressionConstant, -700, 1760)
    zero_spec.set_editor_property('r', 0.0)
    spec_src = _switch_param(mat, 'bSuppressEngineSpecular', zero_spec, '',
                             sig['Specular'][0], sig['Specular'][1],
                             GROUP_SKY, -500, 1760, default=True, sort=91,
                             desc='Drive the engine specular to zero so the sky reflection is the '
                                  'whole response. Off to keep both.')
    spec_src = _switch_param(mat, 'bSkyReflection', spec_src, '',
                             sig['Specular'][0], sig['Specular'][1],
                             GROUP_SKY, -350, 1760, default=False, sort=92)

    # --- output hooks -----------------------------------------------------
    # The last point, and the only one that can reach the emissive and the opacity mask. A stylised
    # pass that replaces the shading rather than joining it belongs here.
    sig['BaseColor'] = (base_src, base_out)
    sig['Emissive'] = (emissive_src, emissive_out)
    sig['Specular'] = (spec_src, '')
    if mask_tex is not None:
        sig['OpacityMask'] = (mask_tex, 'A')
    if glass_opacity is not None:
        opacity_src = glass_opacity
        if INCLUDE_DEBUG:
            # A debug view drawn through 12% glass is a debug view nobody can read.
            solid = _expr(mat, unreal.MaterialExpressionConstant, 300, 750)
            solid.set_editor_property('r', 1.0)
            opacity_src = _switch_param(mat, 'bDebug', solid, '', glass_opacity, '', GROUP_DEBUG,
                                        500, 700, desc=DEBUG_SWITCH_DESC)
        sig['Opacity'] = (opacity_src, '')

    # On a foliage master the blue channel is transmission, and a plant is not metal either way.
    if FOLIAGE:
        no_metal = _expr(mat, unreal.MaterialExpressionConstant, 300, 500)
        no_metal.set_editor_property('r', 0.0)
        sig['Metallic'] = (no_metal, '')

    sig = mob_hooks.apply(mat, mob_hooks.OUTPUT, sig, 700, -1600)

    # --- outputs ----------------------------------------------------------
    MEL.connect_material_property(sig['BaseColor'][0], sig['BaseColor'][1], MP.MP_BASE_COLOR)
    MEL.connect_material_property(sig['Normal'][0], sig['Normal'][1], MP.MP_NORMAL)
    MEL.connect_material_property(sig['Roughness'][0], sig['Roughness'][1], MP.MP_ROUGHNESS)
    MEL.connect_material_property(sig['Specular'][0], sig['Specular'][1], MP.MP_SPECULAR)
    MEL.connect_material_property(sig['Metallic'][0], sig['Metallic'][1], MP.MP_METALLIC)
    MEL.connect_material_property(sig['Emissive'][0], sig['Emissive'][1], MP.MP_EMISSIVE_COLOR)
    if 'OpacityMask' in sig:
        MEL.connect_material_property(sig['OpacityMask'][0], sig['OpacityMask'][1], MP.MP_OPACITY_MASK)
    if 'Opacity' in sig:
        MEL.connect_material_property(sig['Opacity'][0], sig['Opacity'][1], MP.MP_OPACITY)
    # Ambient occlusion is deliberately left at 1. Cavity is already in BaseColor and Specular, and
    # the renderer supplies its own occlusion; feeding a baked map here darkens twice.

    _spread(MEL.get_material_expressions(mat))
    errors = MEL.recompile_material(mat)
    save(mat)
    for e in errors:
        _log('COMPILE ERROR: ' + str(e))
    _log('built M_%s, %d node(s), %d error(s)'
         % (MASTER_NAME, MEL.get_num_material_expressions(mat), len(errors)))
    return mat, errors


# ---------------------------------------------------------------------------
# Material instances
# ---------------------------------------------------------------------------

def _get_or_create_instance(name, parent):
    path = ROOT + '/' + name
    if EAL.does_asset_exist(path):
        mi = unreal.load_asset(path)
    else:
        mi = _tools().create_asset(name, ROOT, unreal.MaterialInstanceConstant,
                                   unreal.MaterialInstanceConstantFactoryNew())
    MEL.set_material_instance_parent(mi, parent)
    return mi


# Every distinct set of static switches is a distinct shader map, and PSO.md records that PSOs are
# per vertex factory times material. Asset instances should parent to one of these rather than
# flipping their own switches, or the PSO count grows with the art.
_INSTANCE_PRESETS = [
    ('Prop', {}),
    ('Building', {'bLayer1': True, 'bVertexPaint': True, 'bWetness': True}),
    ('Rock', {'Layer0_Triplanar': True, 'bWetness': True}),
    ('Lamp', {'bEmissive': True}),
]

# A pane wants none of the building or rock setups, and the opaque presets would be four
# permutations nobody parents a canopy to.
_GLASS_PRESETS = [
    ('Clear', {}),
    ('Emissive', {'bEmissive': True}),
]

_SWITCH_DEFAULTS = {
    'bVertexPaint': True, 'bLayer1': False, 'bLayer2': False,
    'Layer0_Triplanar': False, 'Layer1_Triplanar': False, 'Layer2_Triplanar': False,
    'bEmissiveFromBaseColorAlpha': False,
    'Layer0_TileBreak': False, 'Layer1_TileBreak': False, 'Layer2_TileBreak': False,
    'Layer0_Parallax': False, 'Layer1_Parallax': False, 'Layer2_Parallax': False,
    'Layer0_ParallaxOcclusion': False, 'Layer1_ParallaxOcclusion': False,
    'Layer2_ParallaxOcclusion': False,
    'bWetness': False, 'bColorVariation': False, 'bMacroVariation': False, 'bEmissive': False,
    'bDetail': False, 'bPrimitiveData': False, 'bDebug': False,
    'bAccumulation': False, 'bRipples': False, 'bWind': False, 'bRustle': False,
    'bRustlePerLeafPivot': False, 'bSeeThrough': False,
}


def build_material_instances():
    master = unreal.load_asset(ROOT + '/M_' + MASTER_NAME)
    built = []
    for name, overrides in (_GLASS_PRESETS if GLASS else _INSTANCE_PRESETS):
        mi = _get_or_create_instance('MI_%s_%s' % (MASTER_NAME, name), master)
        for switch, default in _SWITCH_DEFAULTS.items():
            if switch == 'bDetail' and not INCLUDE_DETAIL:
                continue
            if switch.endswith('_TileBreak') and not INCLUDE_TILE_BREAK:
                continue
            if '_Parallax' in switch and not INCLUDE_PARALLAX:
                continue
            if switch == 'bPrimitiveData' and not INCLUDE_PRIMITIVE_DATA:
                continue
            if switch == 'bDebug' and not INCLUDE_DEBUG:
                continue
            if switch == 'bAccumulation' and not INCLUDE_ACCUMULATION:
                continue
            if switch == 'bRipples' and not INCLUDE_RIPPLES:
                continue
            if switch == 'bWind' and not FOLIAGE:
                continue
            if switch in ('bRustle', 'bRustlePerLeafPivot', 'bSeeThrough') and not (FOLIAGE and INCLUDE_RUSTLE):
                continue
            MEL.set_material_instance_static_switch_parameter_value(
                mi, switch, bool(overrides.get(switch, default)))
        save(mi)
        built.append(mi)
    _log('built %d material instance(s)' % len(built))
    return built


def build_all(recipe=None):
    """Everything a recipe can author.

    Pass a recipe asset or its path; the Mat toolbar menu passes the one it was run from. Without
    one the module's own defaults stand, so this still runs from a bare Python console.
    """
    import mob_recipe
    import importlib as _il
    _il.reload(mob_recipe)
    _il.reload(mob_version)
    me = sys.modules[__name__]
    recipe = mob_recipe.load(recipe)
    mob_recipe.apply_surface(me, recipe)

    ensure_weather_parameters()
    if INCLUDE_TRAMPLE:
        ensure_trample_parameters()
    if INCLUDE_RUSTLE:
        ensure_rustle_parameters()
    build_functions()

    # Siblings first, so the module is left describing the recipe that was asked for.
    for other in (mob_recipe.siblings(recipe, mob_recipe.SURFACE) if recipe else []):
        _log('rebuilding %s, which shares these functions' % other.get_name())
        mob_recipe.apply_surface(me, other)
        build_master_material()
        build_material_instances()

    if recipe:
        mob_recipe.apply_surface(me, recipe)
    mat, errors = build_master_material()
    build_material_instances()
    return mat, errors
