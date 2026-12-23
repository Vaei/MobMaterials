"""Authors the landscape master material and its material functions.

Run from the editor's Python console:

    import sys, importlib
    sys.path.append('<PluginDir>/Python')
    import author_landscape as alm
    importlib.reload(alm)
    alm.build_all()

Every phase is idempotent: an existing asset is emptied and rebuilt in place so material
instances and the landscape keep their references.

The heavy maths lives in Shaders/Public/Mob*.ush and is reached from Custom nodes through the
/MobMaterials mapping the module registers, so the graphs here stay thin.

build_all() writes only into the plugin. The phases under PROJECT INTEGRATION below author
assets that belong to a game rather than to the plugin - physical materials, layer infos, grass
types, runtime virtual textures - so their paths are yours to set and they are opt-in.
"""

import math
import sys

import unreal

import mob_hooks
import mob_version

MEL = unreal.MaterialEditingLibrary
EAL = unreal.EditorAssetLibrary

# Where the master and its instances are written. Point this into a project to author a variant
# that carries the project outputs below without dirtying the plugin's own copy.
ROOT = '/MobMaterials/Landscape'

# Base name for the authored assets: M_<MASTER_NAME>, MI_<MASTER_NAME>. A recipe overrides it.
MASTER_NAME = 'MobLandscape'

# Where the material functions live. Leave this alone when ROOT moves: the functions are the same
# either way, and a project master reusing them keeps one copy of the maths.
FN_ROOT = '/MobMaterials/Landscape/Functions'

INCLUDE_DEBUG = True

# Snow, dust or ash settling by which way the ground faces. Arithmetic on values the material
# already has, so this is gated by its Amount rather than by a static switch.
INCLUDE_ACCUMULATION = True

# One layer winning outright along straight runs, instead of blending along the brush's curve.
INCLUDE_SHAPED_EDGES = False
SHAPED_EDGE_CONTROLS = [
    ('Amount', 0.75, '0 is the plain height blend, 1 a hard cut. Between them the cut softens and the '
                     'layers interlock along it'),
    ('FacetSize', 150.0, 'Length in cm of the straight runs an edge is made of'),
    ('FacetAmount', 0.5, 'How far the runs stray from the painted line. 0 follows the brush exactly. '
                         'The strays are wider where the brush was softer'),
    ('Softness', 0.0, 'Widens the cut. 0 is one pixel'),
]

# The layer scattered along the outside of each of BORDERED_LAYERS, or None. Needs shaped edges.
BORDER_LAYER = None
BORDERED_LAYERS = set()
BORDER_CONTROLS = [
    ('Width', 0.8, "How far the border reaches from the edge, as a share of the paint's falloff or the slope up to the rock"),
    ('Fill', 0.85, 'How closely the pieces lie at the edge. They thin out from there'),
]

# The trample mask: what has been walked through, read back out of a render target the trample
# volume draws into. Three taps, so this one does get a static switch.
INCLUDE_TRAMPLE = True
TRAMPLE_MPC = '/MobMaterials/MPC_MobTrample'

# Wetness and how much snow, dust or ash has fallen. Shared with the surface master so the terrain
# and everything standing on it are covered by one number.
WEATHER_MPC = '/MobMaterials/MPC_MobWeather'
SNOW_PARAM = 'Snow'

# Set by mob_recipe so a newly created collection can be written back onto the recipe.
RECIPE = None

# Sample the layers out of three texture arrays rather than three textures each. Pack the arrays
# with mob_arrays.pack() before generating: the master samples whatever is at each slice index and
# has no way to notice that a slice is not the art the layer wanted.
TEXTURE_ARRAYS = False
LAYER_TEXTURE_ROOT = ''

INCLUDES = [
    '/MobMaterials/Public/MobMaterialUtil.ush',
    '/MobMaterials/Public/MobLandscapeBombing.ush',
]

# Base materials always default their texture parameters to these neutrals rather than to real
# art, so a base material never drags unused textures into memory.
# One per sampler type: the defaults have to match or the sampler type check fails.
BASE_TEX_BC = '/MobMaterials/Textures/T_BaseGrey'      # sRGB colour
BASE_TEX_NRM = '/MobMaterials/Textures/T_BaseNormal'   # normal map
BASE_TEX_HRC = '/MobMaterials/Textures/T_BaseLinear'   # linear mask pack

# Paint layers, in blend order. Surface type and physical material are consumed by the
# LayerInfo/physmat phase, not by the material graph itself.
LAYERS = [
    ('Grass',       'SurfaceType1', 'PhysMat_Grass'),
    ('DryGrass',    'SurfaceType1', 'PhysMat_Grass'),
    ('Dirt',        'SurfaceType2', 'PhysMat_Ground'),
    ('PackedDirt',  'SurfaceType2', 'PhysMat_Ground'),
    ('GardenSoil',  'SurfaceType2', 'PhysMat_Ground'),
    ('Gravel',      'SurfaceType2', 'PhysMat_Gravel'),
    ('RakedGravel', 'SurfaceType2', 'PhysMat_Gravel'),
    ('StonePaving', 'SurfaceType8', 'PhysMat_Stone'),
    ('Rock',        'SurfaceType8', 'PhysMat_Stone'),
    ('ForestFloor', 'SurfaceType3', 'PhysMat_ForestFloor'),
    ('SandSilt',    'SurfaceType4', 'PhysMat_Sand'),
]

# How each layer takes footprints: (strength, darkening, roughness target). None for either look
# value means the instance's Trample_ parameter. A layer missing here prints fully with that look.
LAYER_TRAMPLE = {
    'StonePaving': (0.0, None, None),
    'Rock':        (0.0, None, None),
    'SandSilt':    (1.0, 0.95, 0.8),
}

FIT = unreal.FunctionInputType
CMOT = unreal.CustomMaterialOutputType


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
    """Returns an emptied MaterialFunction, creating it if absent."""
    path = FN_ROOT + '/' + name
    if EAL.does_asset_exist(path):
        fn = unreal.load_asset(path)
        _clear_function(fn)
    else:
        fn = _tools().create_asset(name, FN_ROOT, unreal.MaterialFunction,
                                   unreal.MaterialFunctionFactoryNew())
    fn.set_editor_property('description', description)
    fn.set_editor_property('expose_to_library', True)
    fn.set_editor_property('library_categories_text', ['MobMaterials', 'Landscape'])
    return fn


def get_or_create_material(package_path, name):
    """Returns an emptied Material, creating it if absent."""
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


# ---------------------------------------------------------------------------
# MF_MobLandscapeLayer
# ---------------------------------------------------------------------------

_CODE_COORDS = """
float2 T = MobPrepUV(UV, UVScale, UVRotation, UVOffset);
float2 dX = ddx(T);
float2 dY = ddy(T);

DXBase = dX;
DYBase = dY;

UVDual = T * SecondScale + 0.37f;
DXDual = dX * SecondScale;
DYDual = dY * SecondScale;

float3 W = 0;
MobHexCells(T, dX, dY, RotationAmount, BlendContrast,
           UVHex1, DXHex1, DYHex1,
           UVHex2, DXHex2, DYHex2,
           UVHex3, DXHex3, DYHex3, W);
Weights = W;

return T;
"""

_CODE_COMBINE_HEX = """
float4 A = MobHexCombine(Hex1, Hex2, Hex3, Weights);
A.rgb = MobRestoreVariance(A.rgb, Mean, Weights, VarianceRestore);
return A;
"""

_CODE_COMBINE_DUAL = """
return MobDualCombine(Base, Second, float4(Mean, 1.0f), Amount);
"""

_CODE_SHADE = """
// BC: base colour.  NRM: tangent normal, already unpacked by the sampler.
// HRC: r height, g roughness, b cavity.
float3 Col = MobMacroModulate(BC.rgb, MacroNoise, TintA, TintB, TintAmount, MacroValueAmount);
Col = MobApplyHSV(Col, HueShift, Saturation, Value);
Col = MobContrast(Col, Contrast, 0.5f);

float3 N = MobAdjustNormal(NRM.rgb, NormalIntensity, NormalFlipY);
N = MobFlattenNormal(N, saturate(NormalFlatten + NormalFlattenFar * DistanceFade));

float Rough = MobRemap(HRC.g, RoughnessMin, RoughnessMax);
Rough = max(Rough, RoughnessMinFar * DistanceFade);

// Cavity is micro shadowing, so it multiplies base colour and specular further down the chain
// rather than reaching the AO pin. The renderer supplies its own occlusion and a baked one on top
// of it darkens twice.
float Cavity = saturate(pow(max(HRC.b, 0.0f), max(CavityContrast, MOB_EPS)));

OutNormal = N;
OutRoughness = saturate(Rough);
OutCavity = Cavity;
OutHeight = saturate(HRC.r * HeightContrast + HeightOffset);
return Col;
"""

# name, type, default, sort, description
_LAYER_CONTROLS = [
    ('UVScale',          FIT.FUNCTION_INPUT_SCALAR,  1.0,  10, 'Tiles per landscape UV unit'),
    ('UVRotation',       FIT.FUNCTION_INPUT_SCALAR,  0.0,  11, 'Degrees'),
    ('UVOffset',         FIT.FUNCTION_INPUT_VECTOR2, (0.0, 0.0), 12, ''),

    ('HueShift',         FIT.FUNCTION_INPUT_SCALAR,  0.0,  20, 'Degrees'),
    ('Saturation',       FIT.FUNCTION_INPUT_SCALAR,  1.0,  21, ''),
    ('Value',            FIT.FUNCTION_INPUT_SCALAR,  1.0,  22, ''),
    ('Contrast',         FIT.FUNCTION_INPUT_SCALAR,  1.0,  23, 'Pivots on mid grey'),
    ('TintA',            FIT.FUNCTION_INPUT_VECTOR3, (1.0, 1.0, 1.0), 24, 'Macro variation low end'),
    ('TintB',            FIT.FUNCTION_INPUT_VECTOR3, (1.0, 1.0, 1.0), 25, 'Macro variation high end'),
    ('TintAmount',       FIT.FUNCTION_INPUT_SCALAR,  0.0,  26, ''),
    ('MacroValueAmount', FIT.FUNCTION_INPUT_SCALAR,  0.0,  27, 'Brightness swing from macro noise'),

    ('NormalIntensity',  FIT.FUNCTION_INPUT_SCALAR,  1.0,  30, ''),
    ('NormalFlatten',    FIT.FUNCTION_INPUT_SCALAR,  0.0,  31, ''),
    ('NormalFlattenFar', FIT.FUNCTION_INPUT_SCALAR,  0.8,  32, 'Flatten added at full distance fade'),
    ('NormalFlipY',      FIT.FUNCTION_INPUT_SCALAR,  0.0,  33, '1 for DirectX convention source art'),

    ('RoughnessMin',     FIT.FUNCTION_INPUT_SCALAR,  0.0,  40, ''),
    ('RoughnessMax',     FIT.FUNCTION_INPUT_SCALAR,  1.0,  41, ''),
    ('RoughnessMinFar',  FIT.FUNCTION_INPUT_SCALAR,  0.45, 42, 'Floor at full distance fade, kills specular sparkle'),
    ('CavityContrast',   FIT.FUNCTION_INPUT_SCALAR,  1.0,  43, ''),

    ('HeightContrast',   FIT.FUNCTION_INPUT_SCALAR,  1.0,  50, ''),
    ('HeightOffset',     FIT.FUNCTION_INPUT_SCALAR,  0.0,  51, ''),

    ('BlendContrast',    FIT.FUNCTION_INPUT_SCALAR,  4.0,  60, 'Hex tier: weight sharpness'),
    ('RotationAmount',   FIT.FUNCTION_INPUT_SCALAR,  1.0,  61, 'Hex tier: per-cell rotation'),
    ('VarianceRestore',  FIT.FUNCTION_INPUT_SCALAR,  1.0,  62, 'Hex tier: undo blend wash-out'),
    ('MeanColor',        FIT.FUNCTION_INPUT_VECTOR3, (0.5, 0.5, 0.5), 63, 'Mean colour of the source art'),
    ('SecondScale',      FIT.FUNCTION_INPUT_SCALAR,  0.37, 64, 'Dual tier: second UV scale'),
    ('Amount',           FIT.FUNCTION_INPUT_SCALAR,  1.0,  65, 'Dual tier: overlay strength'),
]


def build_layer_function():
    """MF_MobLandscapeLayer: one paint layer, sampled and graded, as material attributes."""
    fn = get_or_create_function(
        'MF_MobLandscapeLayer',
        'Samples and grades one landscape paint layer. Tiling tier is chosen by the '
        'bHexTiling/bDualScale static bools; everything else is a scalar the master feeds '
        'from uniquely named parameters.')

    ins = {}

    tex_type = FIT.FUNCTION_INPUT_TEXTURE2D_ARRAY if TEXTURE_ARRAYS else FIT.FUNCTION_INPUT_TEXTURE2D
    ins['BC'] = fn_input(fn, 'BC', tex_type, -1400, -500, 0,
                         description='Base colour')
    ins['NRM'] = fn_input(fn, 'NRM', tex_type, -1400, -400, 1,
                          description='Tangent normal map')
    ins['HRC'] = fn_input(fn, 'HRC', tex_type, -1400, -300, 2,
                          description='R height, G roughness, B ambient occlusion')
    ins['UV'] = fn_input(fn, 'UV', FIT.FUNCTION_INPUT_VECTOR2, -1400, -200, 2,
                         default=(0.0, 0.0), description='Landscape layer coords')
    ins['MacroNoise'] = fn_input(fn, 'MacroNoise', FIT.FUNCTION_INPUT_SCALAR, -1400, -100, 3,
                                 default=0.5, description='Shared macro noise, sampled once by the master')
    ins['DistanceFade'] = fn_input(fn, 'DistanceFade', FIT.FUNCTION_INPUT_SCALAR, -1400, 0, 4,
                                   default=0.0, description='0 near, 1 far; drives normal flatten and roughness floor')

    y = 100
    for name, in_type, default, sort, desc in _LAYER_CONTROLS:
        ins[name] = fn_input(fn, name, in_type, -1400, y, sort, default=default, description=desc)
        y += 60

    ins['bHexTiling'] = fn_input(fn, 'bHexTiling', FIT.FUNCTION_INPUT_STATIC_BOOL, -1400, y, 70)
    ins['bDualScale'] = fn_input(fn, 'bDualScale', FIT.FUNCTION_INPUT_STATIC_BOOL, -1400, y + 60, 71)

    if TEXTURE_ARRAYS:
        ins['LayerIndex'] = fn_input(fn, 'LayerIndex', FIT.FUNCTION_INPUT_SCALAR, -1400, y + 120, 72,
                                     default=0.0, description='Which slice of the layer arrays this layer is')

    # Coordinate generation. Deliberately touches no texture: see MobLandscapeBombing.ush.
    coord_outputs = []
    for name in ('DXBase', 'DYBase', 'UVDual', 'DXDual', 'DYDual',
                 'UVHex1', 'DXHex1', 'DYHex1',
                 'UVHex2', 'DXHex2', 'DYHex2',
                 'UVHex3', 'DXHex3', 'DYHex3'):
        coord_outputs.append((name, CMOT.CMOT_FLOAT2))
    coord_outputs.append(('Weights', CMOT.CMOT_FLOAT3))

    coords = custom(fn, _CODE_COORDS, CMOT.CMOT_FLOAT2,
                    ['UV', 'UVScale', 'UVRotation', 'UVOffset',
                     'SecondScale', 'BlendContrast', 'RotationAmount'],
                    coord_outputs, -1000, -400, 'Tiling coordinates')
    for pin in ('UV', 'UVScale', 'UVRotation', 'UVOffset',
                'SecondScale', 'BlendContrast', 'RotationAmount'):
        link(ins[pin], '', coords, pin)

    # An array sample takes the slice as a third coordinate, and its gradients have to be the same
    # width as the coordinate they differentiate - the slice does not vary across a pixel, so its
    # derivative is zero. The appends feed taps, so a tier no switch selects prunes them too.
    sliced = {}
    if TEXTURE_ARRAYS:
        zero = _fnexpr(fn, unreal.MaterialExpressionConstant, -1000, -1600)
        zero.set_editor_property('r', 0.0)
        y_slice = -1560
        for out_name in ('', 'UVDual', 'UVHex1', 'UVHex2', 'UVHex3',
                         'DXBase', 'DYBase', 'DXDual', 'DYDual',
                         'DXHex1', 'DYHex1', 'DXHex2', 'DYHex2', 'DXHex3', 'DYHex3'):
            ap = _fnexpr(fn, unreal.MaterialExpressionAppendVector, -850, y_slice)
            link(coords, out_name, ap, 'A')
            link(ins['LayerIndex'] if out_name.startswith('UV') or out_name == '' else zero,
                 '', ap, 'B')
            sliced[out_name] = ap
            y_slice += 90

    def tap(texture_input, sampler_type, uv_out, ddx_out, ddy_out, x, y):
        """One TextureSample on the shared wrap sampler, with explicit gradients.

        The gradients keep mip selection correct across the hex cell boundaries, where the
        rotated coordinates are discontinuous and implicit derivatives would pick a wildly wrong
        mip on the seam.
        """
        s = _fnexpr(fn, unreal.MaterialExpressionTextureSample, x, y)
        s.set_editor_property('sampler_source', unreal.SamplerSourceMode.SSM_WRAP_WORLD_GROUP_SETTINGS)
        s.set_editor_property('mip_value_mode', unreal.TextureMipValueMode.TMVM_DERIVATIVE)
        s.set_editor_property('sampler_type', sampler_type)
        s.set_editor_property('automatic_view_mip_bias', False)
        link(texture_input, '', s, 'Tex')
        if TEXTURE_ARRAYS:
            link(sliced[uv_out], '', s, 'UVs')
            link(sliced[ddx_out], '', s, 'DDX(UVs)')
            link(sliced[ddy_out], '', s, 'DDY(UVs)')
        else:
            link(coords, uv_out, s, 'UVs')
            link(coords, ddx_out, s, 'DDX(UVs)')
            link(coords, ddy_out, s, 'DDY(UVs)')
        return s

    ST = unreal.MaterialSamplerType
    textures = (('BC', ST.SAMPLERTYPE_COLOR), ('NRM', ST.SAMPLERTYPE_NORMAL), ('HRC', ST.SAMPLERTYPE_MASKS))
    taps = {}
    y_tap = -1400
    for tex_name, sampler_type in textures:
        for suffix, uv_out, dx_out, dy_out in (('Base', '', 'DXBase', 'DYBase'),
                                               ('Dual', 'UVDual', 'DXDual', 'DYDual'),
                                               ('Hex1', 'UVHex1', 'DXHex1', 'DYHex1'),
                                               ('Hex2', 'UVHex2', 'DXHex2', 'DYHex2'),
                                               ('Hex3', 'UVHex3', 'DXHex3', 'DYHex3')):
            taps[tex_name + suffix] = tap(ins[tex_name], sampler_type, uv_out, dx_out, dy_out,
                                          -700, y_tap)
            y_tap += 180

    # Combine per tier, then pick a tier. bHexTiling wins over bDualScale.
    finals = {}
    y_comb = -1400
    for tex_name, _sampler_type in textures:
        hex_combine = custom(fn, _CODE_COMBINE_HEX, CMOT.CMOT_FLOAT4,
                             ['Hex1', 'Hex2', 'Hex3', 'Weights', 'Mean', 'VarianceRestore'],
                             [], -400, y_comb, 'Hex weighted blend')
        for i in (1, 2, 3):
            link(taps['%sHex%d' % (tex_name, i)], 'RGBA', hex_combine, 'Hex%d' % i)
        link(coords, 'Weights', hex_combine, 'Weights')
        if tex_name == 'BC':
            link(ins['VarianceRestore'], '', hex_combine, 'VarianceRestore')
            link(ins['MeanColor'], '', hex_combine, 'Mean')
        else:
            # Restoring variance on a normal or a mask pack pushes values outside their valid
            # range, so only the base colour gets it back.
            off = _fnexpr(fn, unreal.MaterialExpressionConstant, -600, y_comb + 60)
            off.set_editor_property('r', 0.0)
            link(off, '', hex_combine, 'VarianceRestore')
            half = _fnexpr(fn, unreal.MaterialExpressionConstant3Vector, -600, y_comb + 110)
            half.set_editor_property('constant', unreal.LinearColor(0.5, 0.5, 0.5, 1.0))
            link(half, '', hex_combine, 'Mean')

        dual_combine = custom(fn, _CODE_COMBINE_DUAL, CMOT.CMOT_FLOAT4,
                              ['Base', 'Second', 'Mean', 'Amount'], [], -400, y_comb + 200,
                              'Dual scale overlay')
        link(taps[tex_name + 'Base'], 'RGBA', dual_combine, 'Base')
        link(taps[tex_name + 'Dual'], 'RGBA', dual_combine, 'Second')
        link(ins['Amount'], '', dual_combine, 'Amount')

        # Modulating about the mean needs the texture's own average. A normal or a mask pack sits
        # around a half by construction, so only the base colour has one worth naming.
        if tex_name == 'BC':
            link(ins['MeanColor'], '', dual_combine, 'Mean')
        else:
            dual_half = _fnexpr(fn, unreal.MaterialExpressionConstant3Vector, -600, y_comb + 260)
            dual_half.set_editor_property('constant', unreal.LinearColor(0.5, 0.5, 0.5, 1.0))
            link(dual_half, '', dual_combine, 'Mean')

        cheap = _fnexpr(fn, unreal.MaterialExpressionStaticSwitch, -200, y_comb + 100)
        link(dual_combine, '', cheap, 'True')
        link(taps[tex_name + 'Base'], 'RGBA', cheap, 'False')
        link(ins['bDualScale'], '', cheap, 'Value')

        final = _fnexpr(fn, unreal.MaterialExpressionStaticSwitch, 0, y_comb + 100)
        link(hex_combine, '', final, 'True')
        link(cheap, '', final, 'False')
        link(ins['bHexTiling'], '', final, 'Value')
        finals[tex_name] = final
        y_comb += 500

    shade_inputs = ['BC', 'NRM', 'HRC', 'MacroNoise', 'DistanceFade',
                    'TintA', 'TintB', 'TintAmount', 'MacroValueAmount',
                    'HueShift', 'Saturation', 'Value', 'Contrast',
                    'NormalIntensity', 'NormalFlatten', 'NormalFlattenFar', 'NormalFlipY',
                    'RoughnessMin', 'RoughnessMax', 'RoughnessMinFar', 'CavityContrast',
                    'HeightContrast', 'HeightOffset']
    shade = custom(fn, _CODE_SHADE, CMOT.CMOT_FLOAT3, shade_inputs,
                   [('OutNormal', CMOT.CMOT_FLOAT3),
                    ('OutRoughness', CMOT.CMOT_FLOAT1),
                    ('OutCavity', CMOT.CMOT_FLOAT1),
                    ('OutHeight', CMOT.CMOT_FLOAT1)],
                   -100, -100, 'Grade the sampled layer')

    for tex_name, _sampler_type in textures:
        link(finals[tex_name], '', shade, tex_name)
    for pin in shade_inputs:
        if pin in ('BC', 'NRM', 'HRC'):
            continue
        link(ins[pin], '', shade, pin)

    out_color = fn_output(fn, 'BaseColor', 300, -300, 0)
    out_normal = fn_output(fn, 'Normal', 300, -200, 1)
    out_rough = fn_output(fn, 'Roughness', 300, -100, 2)
    out_cavity = fn_output(fn, 'Cavity', 300, 0, 3)
    out_height = fn_output(fn, 'Height', 300, 100, 4)

    link(shade, '', out_color, '')
    link(shade, 'OutNormal', out_normal, '')
    link(shade, 'OutRoughness', out_rough, '')
    link(shade, 'OutCavity', out_cavity, '')
    link(shade, 'OutHeight', out_height, '')

    _finish_fn(fn)
    save(fn)
    _log('built MF_MobLandscapeLayer')
    return fn


# ---------------------------------------------------------------------------
# MF_MobHeightBlendPair
# ---------------------------------------------------------------------------

_CODE_HEIGHT_BLEND = """
float Total = WeightA + WeightB;
float Split = WeightB / max(Total, MOB_EPS);
float T = MobHeightBlendAlpha(HeightA, HeightB, Split, Contrast, HeightAmount);
OutHeight = lerp(HeightA, HeightB, T);
OutWeight = Total;
return T;
"""


def build_height_blend_function():
    """MF_MobHeightBlendPair: folds one more layer into the running blend.

    Chaining pairs keeps the master a straight line of ten nodes instead of one Custom node
    with sixty-odd inputs, and the interlocking maths stays in a single HLSL function.
    """
    fn = get_or_create_function(
        'MF_MobHeightBlendPair',
        'Blends the next paint layer into the accumulated result using both layers heights, '
        'so transitions interlock along their detail instead of cross-fading.')

    a_color = fn_input(fn, 'BaseColorA', FIT.FUNCTION_INPUT_VECTOR3, -800, -400, 0, default=(0.0, 0.0, 0.0))
    a_normal = fn_input(fn, 'NormalA', FIT.FUNCTION_INPUT_VECTOR3, -800, -340, 1, default=(0.0, 0.0, 1.0))
    a_rough = fn_input(fn, 'RoughnessA', FIT.FUNCTION_INPUT_SCALAR, -800, -280, 2, default=0.5)
    a_cavity = fn_input(fn, 'CavityA', FIT.FUNCTION_INPUT_SCALAR, -800, -220, 3, default=1.0)
    a_height = fn_input(fn, 'HeightA', FIT.FUNCTION_INPUT_SCALAR, -800, -160, 4, default=0.0)
    a_weight = fn_input(fn, 'WeightA', FIT.FUNCTION_INPUT_SCALAR, -800, -100, 5, default=0.0)

    b_color = fn_input(fn, 'BaseColorB', FIT.FUNCTION_INPUT_VECTOR3, -800, 0, 6, default=(0.0, 0.0, 0.0))
    b_normal = fn_input(fn, 'NormalB', FIT.FUNCTION_INPUT_VECTOR3, -800, 60, 7, default=(0.0, 0.0, 1.0))
    b_rough = fn_input(fn, 'RoughnessB', FIT.FUNCTION_INPUT_SCALAR, -800, 120, 8, default=0.5)
    b_cavity = fn_input(fn, 'CavityB', FIT.FUNCTION_INPUT_SCALAR, -800, 180, 9, default=1.0)
    b_height = fn_input(fn, 'HeightB', FIT.FUNCTION_INPUT_SCALAR, -800, 240, 10, default=0.0)
    b_weight = fn_input(fn, 'WeightB', FIT.FUNCTION_INPUT_SCALAR, -800, 300, 11, default=0.0)

    contrast = fn_input(fn, 'Contrast', FIT.FUNCTION_INPUT_SCALAR, -800, 360, 12, default=0.5,
                        description='Width of the band the layers interlock over')
    height_amount = fn_input(fn, 'HeightAmount', FIT.FUNCTION_INPUT_SCALAR, -800, 420, 13, default=0.35,
                             description='0 is a plain gradient from the paint weight, 1 is fully height-interlocked')

    blend = custom(fn, _CODE_HEIGHT_BLEND, CMOT.CMOT_FLOAT1,
                   ['HeightA', 'WeightA', 'HeightB', 'WeightB', 'Contrast', 'HeightAmount'],
                   [('OutHeight', CMOT.CMOT_FLOAT1), ('OutWeight', CMOT.CMOT_FLOAT1)],
                   -400, 0, 'Height-aware blend alpha')

    link(a_height, '', blend, 'HeightA')
    link(a_weight, '', blend, 'WeightA')
    link(b_height, '', blend, 'HeightB')
    link(b_weight, '', blend, 'WeightB')
    link(contrast, '', blend, 'Contrast')
    link(height_amount, '', blend, 'HeightAmount')

    def lerp_node(src_a, src_b, x, y):
        node = _fnexpr(fn, unreal.MaterialExpressionLinearInterpolate, x, y)
        link(src_a, '', node, 'A')
        link(src_b, '', node, 'B')
        link(blend, '', node, 'Alpha')
        return node

    mix_color = lerp_node(a_color, b_color, -100, -300)
    mix_normal = lerp_node(a_normal, b_normal, -100, -150)
    mix_rough = lerp_node(a_rough, b_rough, -100, 0)
    mix_cavity = lerp_node(a_cavity, b_cavity, -100, 150)

    normalize = _fnexpr(fn, unreal.MaterialExpressionNormalize, 100, -150)
    link(mix_normal, '', normalize, '')

    link(mix_color, '', fn_output(fn, 'BaseColor', 400, -300, 0), '')
    link(normalize, '', fn_output(fn, 'Normal', 400, -200, 1), '')
    link(mix_rough, '', fn_output(fn, 'Roughness', 400, -100, 2), '')
    link(mix_cavity, '', fn_output(fn, 'Cavity', 400, 0, 3), '')
    link(blend, 'OutHeight', fn_output(fn, 'Height', 400, 100, 4), '')
    link(blend, 'OutWeight', fn_output(fn, 'Weight', 400, 200, 5), '')

    _finish_fn(fn)
    save(fn)
    _log('built MF_MobHeightBlendPair')
    return fn


# ---------------------------------------------------------------------------
# MF_MobLayerWeight
# ---------------------------------------------------------------------------

_CODE_LAYER_WEIGHT = """
float Slope = 1.0f - MobSlopeMask(WorldNormal, SlopeMin, SlopeMax);
float Altitude = MobAltitudeMask(WorldZ, AltitudeMin, AltitudeMax, AltitudeFeather);
return saturate(RawWeight * lerp(1.0f, Slope, SlopeAmount) * lerp(1.0f, Altitude, AltitudeAmount));
"""


def build_layer_weight_function():
    """MF_MobLayerWeight: gates a painted weight by slope and altitude.

    The master samples raw weights with LandscapeLayerSample rather than handing them to a
    LandscapeLayerBlend, because a blend node gives no access to the weight itself and these
    masks have to multiply into it.
    """
    fn = get_or_create_function(
        'MF_MobLayerWeight',
        'Masks one paint layer weight by slope and world height so a layer can refuse to '
        'appear on cliffs or below a waterline.')

    raw = fn_input(fn, 'RawWeight', FIT.FUNCTION_INPUT_SCALAR, -600, -200, 0, default=0.0)
    wnormal = fn_input(fn, 'WorldNormal', FIT.FUNCTION_INPUT_VECTOR3, -600, -140, 1, default=(0.0, 0.0, 1.0))
    wz = fn_input(fn, 'WorldZ', FIT.FUNCTION_INPUT_SCALAR, -600, -80, 2, default=0.0)
    smin = fn_input(fn, 'SlopeMin', FIT.FUNCTION_INPUT_SCALAR, -600, -20, 3, default=30.0)
    smax = fn_input(fn, 'SlopeMax', FIT.FUNCTION_INPUT_SCALAR, -600, 40, 4, default=55.0)
    samt = fn_input(fn, 'SlopeAmount', FIT.FUNCTION_INPUT_SCALAR, -600, 100, 5, default=0.0)
    amin = fn_input(fn, 'AltitudeMin', FIT.FUNCTION_INPUT_SCALAR, -600, 160, 6, default=-100000.0)
    amax = fn_input(fn, 'AltitudeMax', FIT.FUNCTION_INPUT_SCALAR, -600, 220, 7, default=100000.0)
    afeather = fn_input(fn, 'AltitudeFeather', FIT.FUNCTION_INPUT_SCALAR, -600, 280, 8, default=200.0)
    aamt = fn_input(fn, 'AltitudeAmount', FIT.FUNCTION_INPUT_SCALAR, -600, 340, 9, default=0.0)

    node = custom(fn, _CODE_LAYER_WEIGHT, CMOT.CMOT_FLOAT1,
                  ['RawWeight', 'WorldNormal', 'WorldZ', 'SlopeMin', 'SlopeMax', 'SlopeAmount',
                   'AltitudeMin', 'AltitudeMax', 'AltitudeFeather', 'AltitudeAmount'],
                  [], -200, 0, 'Slope and altitude gate')

    for pin, src in (('RawWeight', raw), ('WorldNormal', wnormal), ('WorldZ', wz),
                     ('SlopeMin', smin), ('SlopeMax', smax), ('SlopeAmount', samt),
                     ('AltitudeMin', amin), ('AltitudeMax', amax),
                     ('AltitudeFeather', afeather), ('AltitudeAmount', aamt)):
        link(src, '', node, pin)

    link(node, '', fn_output(fn, 'Weight', 200, 0, 0), '')

    _finish_fn(fn)
    save(fn)
    _log('built MF_MobLayerWeight')
    return fn


# ---------------------------------------------------------------------------
# Overlays
# ---------------------------------------------------------------------------

# Base attributes every overlay receives and hands back, and the matching overlay-side pins.
_ATTR = [
    ('BaseColor', FIT.FUNCTION_INPUT_VECTOR3, (0.0, 0.0, 0.0)),
    ('Normal',    FIT.FUNCTION_INPUT_VECTOR3, (0.0, 0.0, 1.0)),
    ('Roughness', FIT.FUNCTION_INPUT_SCALAR,  0.5),
    ('Cavity',    FIT.FUNCTION_INPUT_SCALAR,  1.0),
    ('Height',    FIT.FUNCTION_INPUT_SCALAR,  0.0),
]


def _attr_inputs(fn, suffix, x, sort_base):
    """Creates the five attribute inputs, suffixed so base and overlay sets do not collide."""
    out = {}
    y = -400
    for i, (name, in_type, default) in enumerate(_ATTR):
        out[name] = fn_input(fn, name + suffix, in_type, x, y, sort_base + i, default=default)
        y += 60
    return out


def _attr_outputs(fn, base, over, alpha_node, alpha_out, x):
    """Lerps every attribute from base to overlay by alpha and wires the function outputs."""
    y = -300
    for i, (name, _t, _d) in enumerate(_ATTR):
        mix = _fnexpr(
            fn, unreal.MaterialExpressionLinearInterpolate, x, y)
        link(base[name], '', mix, 'A')
        link(over[name], '', mix, 'B')
        link(alpha_node, alpha_out, mix, 'Alpha')
        src = mix
        if name == 'Normal':
            src = _fnexpr(
                fn, unreal.MaterialExpressionNormalize, x + 200, y)
            link(mix, '', src, '')
        link(src, '', fn_output(fn, name, x + 400, y, i), '')
        y += 120


_CODE_SLOPE_ROCK = """
float Slope = MobSlopeMask(WorldNormal, SlopeStart, SlopeEnd);
float Cut = MobShapedEdge(Slope * 2.0f - 1.0f + EdgeNoise, EdgeSoftness, EdgeAmount);
Slope = saturate(Slope + (MacroNoise - 0.5f) * NoiseAmount);
float T = MobHeightBlendAlpha(Height, RockHeight, Slope, HeightContrast, HeightAmount);
T = lerp(T, Cut, Shaped > 0.5f ? saturate(EdgeAmount) : 0.0f);
OutMask = T;
return T;
"""


def build_slope_rock_function():
    """MF_MobSlopeRock: replaces the painted result with rock as the ground turns vertical."""
    fn = get_or_create_function(
        'MF_MobSlopeRock',
        'Swaps the blended surface for the rock layer on steep ground. Runs after the paint '
        'blend so it costs one transition rather than a slot in every layer.')

    base = _attr_inputs(fn, '', -1000, 0)
    rock = _attr_inputs(fn, 'Rock', -1000, 10)
    wnormal = fn_input(fn, 'WorldNormal', FIT.FUNCTION_INPUT_VECTOR3, -1000, 300, 20, default=(0.0, 0.0, 1.0))
    noise = fn_input(fn, 'MacroNoise', FIT.FUNCTION_INPUT_SCALAR, -1000, 360, 21, default=0.5)
    s_start = fn_input(fn, 'SlopeStart', FIT.FUNCTION_INPUT_SCALAR, -1000, 420, 22, default=32.0)
    s_end = fn_input(fn, 'SlopeEnd', FIT.FUNCTION_INPUT_SCALAR, -1000, 480, 23, default=55.0)
    contrast = fn_input(fn, 'HeightContrast', FIT.FUNCTION_INPUT_SCALAR, -1000, 540, 24, default=0.5)
    rock_amount = fn_input(fn, 'HeightAmount', FIT.FUNCTION_INPUT_SCALAR, -1000, 570, 26, default=0.5)
    noise_amt = fn_input(fn, 'NoiseAmount', FIT.FUNCTION_INPUT_SCALAR, -1000, 600, 25, default=0.15,
                         description='Breaks the slope threshold so it does not read as a contour line')
    shaped = fn_input(fn, 'Shaped', FIT.FUNCTION_INPUT_SCALAR, -1000, 660, 27, default=0.0,
                      description='1 cuts the edge along EdgeNoise instead of interlocking it by height')
    edge_noise = fn_input(fn, 'EdgeNoise', FIT.FUNCTION_INPUT_SCALAR, -1000, 720, 28, default=0.0)
    edge_soft = fn_input(fn, 'EdgeSoftness', FIT.FUNCTION_INPUT_SCALAR, -1000, 780, 29, default=0.0)
    edge_amount = fn_input(fn, 'EdgeAmount', FIT.FUNCTION_INPUT_SCALAR, -1000, 840, 30, default=1.0)

    node = custom(fn, _CODE_SLOPE_ROCK, CMOT.CMOT_FLOAT1,
                  ['WorldNormal', 'MacroNoise', 'Height', 'RockHeight',
                   'SlopeStart', 'SlopeEnd', 'HeightContrast', 'HeightAmount', 'NoiseAmount',
                   'Shaped', 'EdgeNoise', 'EdgeSoftness', 'EdgeAmount'],
                  [('OutMask', CMOT.CMOT_FLOAT1)], -600, 0, 'Slope transition')
    _include_edge(node)
    link(shaped, '', node, 'Shaped')
    link(edge_noise, '', node, 'EdgeNoise')
    link(edge_soft, '', node, 'EdgeSoftness')
    link(edge_amount, '', node, 'EdgeAmount')

    link(wnormal, '', node, 'WorldNormal')
    link(noise, '', node, 'MacroNoise')
    link(base['Height'], '', node, 'Height')
    link(rock['Height'], '', node, 'RockHeight')
    link(s_start, '', node, 'SlopeStart')
    link(s_end, '', node, 'SlopeEnd')
    link(contrast, '', node, 'HeightContrast')
    link(rock_amount, '', node, 'HeightAmount')
    link(noise_amt, '', node, 'NoiseAmount')

    _attr_outputs(fn, base, rock, node, '', -200)
    link(node, 'OutMask', fn_output(fn, 'Mask', 200, 400, 5), '')

    _finish_fn(fn)
    save(fn)
    _log('built MF_MobSlopeRock')
    return fn


_CODE_MOSS = """
float Slope = MobSlopeMask(WorldNormal, SlopeMin, SlopeMax);
float SlopeTerm = lerp(1.0f - Slope, Slope, SlopeFavour);
float Cavity = MobMicroCavity(Height, CavityBias, CavityContrast);
float Shade = MobShadeMask(WorldNormal, SunDirection, ShadeSoftness);
float Noise = saturate((MacroNoise - NoiseBias) * NoiseContrast + 0.5f);

float M = Amount;
M *= lerp(1.0f, SlopeTerm, SlopeAmount);
M *= lerp(1.0f, Cavity, CavityAmount);
M *= lerp(1.0f, Shade, ShadeAmount);
M *= lerp(1.0f, Noise, NoiseAmount);
M = saturate(M + PaintWeight);

float T = MobHeightBlendAlpha(Height, MossHeight, M, HeightContrast, HeightAmount);
OutMask = T;
return T;
"""


def build_moss_function():
    """MF_MobTerrainMoss: procedural moss in the damp, shaded, crevice-heavy places."""
    fn = get_or_create_function(
        'MF_MobTerrainMoss',
        'Adds moss where the ground is shaded, concave and rough. SlopeFavour aimed at 1 puts '
        'it on rock faces, which is what turns the procedural slope rock into mossy rock.')

    base = _attr_inputs(fn, '', -1200, 0)
    moss = _attr_inputs(fn, 'Moss', -1200, 10)

    wnormal = fn_input(fn, 'WorldNormal', FIT.FUNCTION_INPUT_VECTOR3, -1200, 300, 20, default=(0.0, 0.0, 1.0))
    sun = fn_input(fn, 'SunDirection', FIT.FUNCTION_INPUT_VECTOR3, -1200, 360, 21, default=(0.0, 0.0, -1.0),
                   description='Points from sky to ground; drive from a parameter collection')
    noise = fn_input(fn, 'MacroNoise', FIT.FUNCTION_INPUT_SCALAR, -1200, 420, 22, default=0.5)
    paint = fn_input(fn, 'PaintWeight', FIT.FUNCTION_INPUT_SCALAR, -1200, 480, 23, default=0.0,
                     description='Painted Moss layer, added on top of the procedural mask')

    controls = [
        ('Amount',         0.0,  30, 'Global moss density'),
        ('SlopeMin',       20.0, 31, ''),
        ('SlopeMax',       60.0, 32, ''),
        ('SlopeFavour',    1.0,  33, '0 favours flat ground, 1 favours rock faces'),
        ('SlopeAmount',    1.0,  34, ''),
        ('CavityBias',     0.0,  35, ''),
        ('CavityContrast', 1.5,  36, ''),
        ('CavityAmount',   1.0,  37, ''),
        ('ShadeSoftness',  0.5,  38, ''),
        ('ShadeAmount',    1.0,  39, ''),
        ('NoiseBias',      0.5,  40, ''),
        ('NoiseContrast',  2.0,  41, ''),
        ('NoiseAmount',    1.0,  42, ''),
        ('HeightContrast', 0.4,  43, ''),
        ('HeightAmount',   0.4,  44, '0 is a plain gradient, 1 is fully height-interlocked'),
    ]
    ctl = {}
    y = 540
    for name, default, sort, desc in controls:
        ctl[name] = fn_input(fn, name, FIT.FUNCTION_INPUT_SCALAR, -1200, y, sort,
                             default=default, description=desc)
        y += 60

    pins = (['WorldNormal', 'SunDirection', 'MacroNoise', 'PaintWeight', 'Height', 'MossHeight']
            + [c[0] for c in controls])
    node = custom(fn, _CODE_MOSS, CMOT.CMOT_FLOAT1, pins,
                  [('OutMask', CMOT.CMOT_FLOAT1)], -700, 0, 'Moss mask')

    link(wnormal, '', node, 'WorldNormal')
    link(sun, '', node, 'SunDirection')
    link(noise, '', node, 'MacroNoise')
    link(paint, '', node, 'PaintWeight')
    link(base['Height'], '', node, 'Height')
    link(moss['Height'], '', node, 'MossHeight')
    for name, _d, _s, _desc in controls:
        link(ctl[name], '', node, name)

    _attr_outputs(fn, base, moss, node, '', -300)
    link(node, 'OutMask', fn_output(fn, 'Mask', 100, 400, 5), '')

    _finish_fn(fn)
    save(fn)
    _log('built MF_MobTerrainMoss')
    return fn


_CODE_WETNESS = """
float Cavity = MobMicroCavity(Height, CavityBias, CavityContrast);
float Rain = Amount * lerp(1.0f, Cavity, CavityAmount);
float W = saturate(Rain + PaintWeight);

// Standing water sits in the deepest part of the cavity, so it needs a harder threshold than
// the damp darkening around it.
float Puddle = saturate((Cavity - (1.0f - PuddleDepth)) * 8.0f) * saturate(Rain * PuddleAmount + PaintWeight);

float3 Col = BaseColor * lerp(1.0f, Darkening, W);
float Rough = lerp(Roughness, RoughnessTarget, W);
float3 N = MobFlattenNormal(Normal, saturate(NormalFlatten * W));

Rough = lerp(Rough, PuddleRoughness, Puddle);
N = MobFlattenNormal(N, Puddle);

OutNormal = N;
OutRoughness = saturate(Rough);
OutMask = W;
OutPuddle = Puddle;
return Col;
"""


def build_wetness_function():
    """MF_MobTerrainWetness: damp darkening plus standing water in the crevices."""
    fn = get_or_create_function(
        'MF_MobTerrainWetness',
        'Darkens and smooths the surface where it is wet, and flattens it out completely where '
        'water stands. Mask feeds the physical material output so wet dirt reads as mud.')

    base = _attr_inputs(fn, '', -900, 0)
    paint = fn_input(fn, 'PaintWeight', FIT.FUNCTION_INPUT_SCALAR, -900, 300, 20, default=0.0)

    controls = [
        ('Amount',          0.0,  30, 'Global wetness'),
        ('Darkening',       0.55, 31, 'Base colour multiplier when fully wet'),
        ('RoughnessTarget', 0.25, 32, ''),
        ('NormalFlatten',   0.4,  33, ''),
        ('CavityBias',      0.0,  34, ''),
        ('CavityContrast',  2.0,  35, ''),
        ('CavityAmount',    1.0,  36, ''),
        ('PuddleDepth',     0.15, 37, 'How deep a crevice has to be before water stands in it'),
        ('PuddleRoughness', 0.05, 38, ''),
        ('PuddleAmount',    1.0,  39, 'How far the weather fills puddles. Painted ones are always full'),
    ]
    ctl = {}
    y = 360
    for name, default, sort, desc in controls:
        ctl[name] = fn_input(fn, name, FIT.FUNCTION_INPUT_SCALAR, -900, y, sort,
                             default=default, description=desc)
        y += 60

    pins = ['BaseColor', 'Normal', 'Roughness', 'Height', 'PaintWeight'] + [c[0] for c in controls]
    node = custom(fn, _CODE_WETNESS, CMOT.CMOT_FLOAT3, pins,
                  [('OutNormal', CMOT.CMOT_FLOAT3),
                   ('OutRoughness', CMOT.CMOT_FLOAT1),
                   ('OutMask', CMOT.CMOT_FLOAT1),
                   ('OutPuddle', CMOT.CMOT_FLOAT1)],
                  -400, 0, 'Wetness')

    for pin in ('BaseColor', 'Normal', 'Roughness', 'Height'):
        link(base[pin], '', node, pin)
    link(paint, '', node, 'PaintWeight')
    for name, _d, _s, _desc in controls:
        link(ctl[name], '', node, name)

    link(node, '', fn_output(fn, 'BaseColor', 0, -300, 0), '')
    link(node, 'OutNormal', fn_output(fn, 'Normal', 0, -200, 1), '')
    link(node, 'OutRoughness', fn_output(fn, 'Roughness', 0, -100, 2), '')
    link(base['Cavity'], '', fn_output(fn, 'Cavity', 0, 0, 3), '')
    link(base['Height'], '', fn_output(fn, 'Height', 0, 100, 4), '')
    link(node, 'OutMask', fn_output(fn, 'Mask', 0, 200, 5), '')
    link(node, 'OutPuddle', fn_output(fn, 'Puddle', 0, 300, 6), '')

    _finish_fn(fn)
    save(fn)
    _log('built MF_MobTerrainWetness')
    return fn


_CODE_ACCUMULATION = """
// Trample takes the covering back off rather than scaling what settles, so a print through snow
// is the ground showing again and not a thinner snow.
float Fall = Amount * saturate(1.0f - Trample * TrampleErase);
float A = MobAccumulation(WorldNormalZ, Cavity, MacroNoise, Fall, Facing, CavityBias, NoiseAmount);

float3 N;
float R;
float3 Col = MobApplyAccumulation(BaseColor, Normal, Roughness, Colour, CoverRoughness, A, N, R);

OutNormal = N;
OutRoughness = R;
OutMask = A;
return Col;
"""


def build_accumulation_function():
    """MF_MobTerrainAccumulation: snow, dust or ash settling by which way the ground faces."""
    fn = get_or_create_function(
        'MF_MobTerrainAccumulation',
        'Lays a covering over the terrain, weighted by facing and biased into the crevices. Costs '
        'no samples: it reuses the blended cavity and the surface normal.')

    base = _attr_inputs(fn, '', -900, 0)
    wnz = fn_input(fn, 'WorldNormalZ', FIT.FUNCTION_INPUT_SCALAR, -900, 300, 20, default=1.0)
    noise = fn_input(fn, 'MacroNoise', FIT.FUNCTION_INPUT_SCALAR, -900, 360, 21, default=0.5)
    trample = fn_input(fn, 'Trample', FIT.FUNCTION_INPUT_SCALAR, -900, 420, 22, default=0.0,
                       description='Where the ground has been walked through')
    colour = fn_input(fn, 'Colour', FIT.FUNCTION_INPUT_VECTOR3, -900, 480, 23,
                      default=(0.86, 0.90, 0.96))

    controls = [
        ('Amount',          0.0,  30, 'How much has fallen. This is the one to drive'),
        ('Facing',          0.6,  31, 'How up-facing the ground must be to hold any'),
        ('CavityBias',      0.4,  32, 'How much it favours crevices, where a thin covering starts'),
        ('NoiseAmount',     0.5,  33, 'Breaks the line between covered and bare'),
        ('CoverRoughness',  0.85, 34, ''),
        ('TrampleErase',    1.0,  35, 'How completely a footprint clears the covering'),
    ]
    ctl = {}
    y = 540
    for name, default, sort, desc in controls:
        ctl[name] = fn_input(fn, name, FIT.FUNCTION_INPUT_SCALAR, -900, y, sort,
                             default=default, description=desc)
        y += 60

    pins = (['BaseColor', 'Normal', 'Roughness', 'Cavity', 'WorldNormalZ', 'MacroNoise',
             'Trample', 'Colour'] + [c[0] for c in controls])
    node = custom(fn, _CODE_ACCUMULATION, CMOT.CMOT_FLOAT3, pins,
                  [('OutNormal', CMOT.CMOT_FLOAT3),
                   ('OutRoughness', CMOT.CMOT_FLOAT1),
                   ('OutMask', CMOT.CMOT_FLOAT1)],
                  -400, 0, 'Accumulation')

    for pin in ('BaseColor', 'Normal', 'Roughness', 'Cavity'):
        link(base[pin], '', node, pin)
    link(wnz, '', node, 'WorldNormalZ')
    link(noise, '', node, 'MacroNoise')
    link(trample, '', node, 'Trample')
    link(colour, '', node, 'Colour')
    for name, _d, _s, _desc in controls:
        link(ctl[name], '', node, name)

    link(node, '', fn_output(fn, 'BaseColor', 0, -300, 0), '')
    link(node, 'OutNormal', fn_output(fn, 'Normal', 0, -200, 1), '')
    link(node, 'OutRoughness', fn_output(fn, 'Roughness', 0, -100, 2), '')
    link(base['Cavity'], '', fn_output(fn, 'Cavity', 0, 0, 3), '')
    link(base['Height'], '', fn_output(fn, 'Height', 0, 100, 4), '')
    link(node, 'OutMask', fn_output(fn, 'Mask', 0, 200, 5), '')

    _finish_fn(fn)
    save(fn)
    _log('built MF_MobTerrainAccumulation')
    return fn


# ---------------------------------------------------------------------------
# Trample
# ---------------------------------------------------------------------------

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


def build_trample_function():
    """MF_MobTrample: reads the trample render target and hands back a depth and a slope."""
    fn = get_or_create_function(
        'MF_MobTrample',
        'Samples the trample render target three times - the point and one texel along each axis - '
        'and returns how deep the ground has been walked in and which way that surface now slopes.')

    tex = fn_input(fn, 'Mask', FIT.FUNCTION_INPUT_TEXTURE2D, -1200, -300, 0,
                   description='The render target AMobTrampleVolume draws into')
    wpos = fn_input(fn, 'WorldPos', FIT.FUNCTION_INPUT_VECTOR3, -1200, -200, 1,
                    default=(0.0, 0.0, 0.0))
    centre = fn_input(fn, 'Centre', FIT.FUNCTION_INPUT_VECTOR3, -1200, -140, 2,
                      default=(0.0, 0.0, 0.0), description='Volume centre, from the collection')
    extent = fn_input(fn, 'Extent', FIT.FUNCTION_INPUT_VECTOR3, -1200, -80, 3,
                      default=(1000.0, 1000.0, 4.0),
                      description='Volume half size in XY, world size of one texel in Z')
    depth = fn_input(fn, 'Depth', FIT.FUNCTION_INPUT_SCALAR, -1200, -20, 4, default=1.0,
                     description='Scales what the target holds into how deep a print reads')

    uv = custom(fn, _CODE_TRAMPLE_UV, CMOT.CMOT_FLOAT2,
                ['WorldPos', 'Centre', 'Extent'],
                [('OutAlongX', CMOT.CMOT_FLOAT2), ('OutAlongY', CMOT.CMOT_FLOAT2),
                 ('OutInside', CMOT.CMOT_FLOAT1)],
                -900, -300, 'Trample coordinates')
    link(wpos, '', uv, 'WorldPos')
    link(centre, '', uv, 'Centre')
    link(extent, '', uv, 'Extent')

    def tap(uv_out, x, y):
        """One tap on the shared clamp sampler.

        Clamp rather than wrap: the mask is a window onto the world, and a wrapped one would
        repeat the far side of the volume along its edge. The coordinate is continuous across the
        surface, so the derivatives can stay implicit.
        """
        s = _fnexpr(fn, unreal.MaterialExpressionTextureSample, x, y)
        s.set_editor_property('sampler_source', unreal.SamplerSourceMode.SSM_CLAMP_WORLD_GROUP_SETTINGS)
        s.set_editor_property('sampler_type', unreal.MaterialSamplerType.SAMPLERTYPE_MASKS)
        s.set_editor_property('automatic_view_mip_bias', False)
        link(tex, '', s, 'Tex')
        link(uv, uv_out, s, 'UVs')
        return s

    here = tap('', -600, -400)
    along_x = tap('OutAlongX', -600, -200)
    along_y = tap('OutAlongY', -600, 0)

    read = custom(fn, _CODE_TRAMPLE_READ, CMOT.CMOT_FLOAT1,
                  ['Centre', 'AlongX', 'AlongY', 'Inside', 'Depth', 'Extent'],
                  [('OutGradient', CMOT.CMOT_FLOAT2)], -300, -300, 'Trample depth')
    link(here, 'R', read, 'Centre')
    link(along_x, 'R', read, 'AlongX')
    link(along_y, 'R', read, 'AlongY')
    link(uv, 'OutInside', read, 'Inside')
    link(depth, '', read, 'Depth')
    link(extent, '', read, 'Extent')

    link(read, '', fn_output(fn, 'Mask', 0, -300, 0), '')
    link(read, 'OutGradient', fn_output(fn, 'Gradient', 0, -200, 1), '')

    _finish_fn(fn)
    save(fn)
    _log('built MF_MobTrample')
    return fn


_CODE_TRAMPLE_APPLY = """
float3 N;
float R;
float3 Col = MobApplyTrample(BaseColor, Normal, Roughness, Gradient, Mask,
	Darkening, RoughnessTarget, NormalStrength, Parameters.TangentToWorld, N, R);

OutNormal = N;
OutRoughness = R;
return Col;
"""


def build_trample_apply_function():
    """MF_MobTrampleApply: darkens, roughens and dents the ground that has been walked through."""
    fn = get_or_create_function(
        'MF_MobTrampleApply',
        'Applies the trample mask to the finished surface. Runs after accumulation, so a print '
        'through snow shows the dent rather than having it flattened away by the covering.')

    base = _attr_inputs(fn, '', -900, 0)
    mask = fn_input(fn, 'Mask', FIT.FUNCTION_INPUT_SCALAR, -900, 300, 20, default=0.0)
    grad = fn_input(fn, 'Gradient', FIT.FUNCTION_INPUT_VECTOR2, -900, 360, 21, default=(0.0, 0.0))

    controls = [
        ('Darkening',       0.7,  30, 'Base colour multiplier where the ground is fully broken'),
        ('RoughnessTarget', 0.35, 31, 'Wet mud is smoother, broken snow is rougher. Both live here'),
        ('NormalStrength',  1.0,  32, 'How far the trench tilts the surface'),
    ]
    ctl = {}
    y = 420
    for name, default, sort, desc in controls:
        ctl[name] = fn_input(fn, name, FIT.FUNCTION_INPUT_SCALAR, -900, y, sort,
                             default=default, description=desc)
        y += 60

    pins = ['BaseColor', 'Normal', 'Roughness', 'Mask', 'Gradient'] + [c[0] for c in controls]
    node = custom(fn, _CODE_TRAMPLE_APPLY, CMOT.CMOT_FLOAT3, pins,
                  [('OutNormal', CMOT.CMOT_FLOAT3), ('OutRoughness', CMOT.CMOT_FLOAT1)],
                  -400, 0, 'Trample')

    for pin in ('BaseColor', 'Normal', 'Roughness'):
        link(base[pin], '', node, pin)
    link(mask, '', node, 'Mask')
    link(grad, '', node, 'Gradient')
    for name, _d, _s, _desc in controls:
        link(ctl[name], '', node, name)

    link(node, '', fn_output(fn, 'BaseColor', 0, -300, 0), '')
    link(node, 'OutNormal', fn_output(fn, 'Normal', 0, -200, 1), '')
    link(node, 'OutRoughness', fn_output(fn, 'Roughness', 0, -100, 2), '')
    link(base['Cavity'], '', fn_output(fn, 'Cavity', 0, 0, 3), '')
    link(base['Height'], '', fn_output(fn, 'Height', 0, 100, 4), '')

    _finish_fn(fn)
    save(fn)
    _log('built MF_MobTrampleApply')
    return fn


_CODE_TRAMPLE_VERTEX_UV = """
float In;
float2 UV = MobTrampleUV(WorldPos, Centre, Extent.xy, In);
OutInside = In;
return UV;
"""

_CODE_TRAMPLE_OFFSET = """
// Down only, and never up: a print is ground that has been pushed in, and lifting a vertex would
// tear the surface away from the collision that did not move with it.
float Sink = saturate(Mask) * saturate(Inside) * max(Depth, 0.0f);
Sink *= 1.0f - MobDistanceFade(CameraDistance, FadeStart, FadeLength);
return float3(0.0f, 0.0f, -Sink);
"""


def _trample_response(layer):
    return LAYER_TRAMPLE.get(layer, (1.0, None, None))


def _trample_is_uniform():
    """True when every layer prints fully with the instance's look, so no response is needed."""
    return all(_trample_response(layer) == (1.0, None, None) for layer, _s, _p in LAYERS)


def _trample_response_code(rock_layer):
    """How strongly, and with what look, the ground under each pixel takes a print.

    Summed from the layer weights like the footstep surfaces are, then handed to slope rock where
    the ground is steep and to the instance's own look where a covering lies on top.
    """
    def term(value, fallback):
        return fallback if value is None else '%.4f' % value

    strength, darkening, rough = [], [], []
    for layer, _s, _p in LAYERS:
        s, d, r = _trample_response(layer)
        w = layer + 'W'
        strength.append('%s * %.4f' % (w, s))
        darkening.append('%s * %s' % (w, term(d, 'Darkening')))
        rough.append('%s * %s' % (w, term(r, 'RoughnessTarget')))

    rs, rd, rr = _trample_response(rock_layer)
    total = ' + '.join(layer + 'W' for layer, _s, _p in LAYERS)
    return '\n'.join([
        'float Total = max(%s, MOB_EPS);' % total,
        'float S = (%s) / Total;' % ' + '.join(strength),
        'float D = (%s) / Total;' % ' + '.join(darkening),
        'float R = (%s) / Total;' % ' + '.join(rough),
        '',
        'S = lerp(S, %.4f, SlopeMask);' % rs,
        'D = lerp(D, %s, SlopeMask);' % term(rd, 'Darkening'),
        'R = lerp(R, %s, SlopeMask);' % term(rr, 'RoughnessTarget'),
        '',
        '// A covering takes prints whatever it lies on, and looks like the covering when it does.',
        'S = lerp(S, 1.0f, Cover);',
        'D = lerp(D, Darkening, Cover);',
        'R = lerp(R, RoughnessTarget, Cover);',
        '',
        'OutGradient = Gradient * S;',
        'OutDarkening = D;',
        'OutRoughnessTarget = R;',
        'return Mask * S;',
    ])


def _trample_strength_is_uniform():
    return all(_trample_response(layer)[0] == 1.0 for layer, _s, _p in LAYERS)


def _trample_vertex_layers():
    """Layers the vertex strength has to sample: the ones that resist prints, or every painted
    layer when the base resists, because the base weight is what the others leave."""
    base = LAYERS[0][0]
    painted = [layer for layer, _s, _p in LAYERS[1:]]
    if _trample_response(base)[0] < 1.0:
        return painted
    return [layer for layer in painted if _trample_response(layer)[0] < 1.0]


def _trample_vertex_code(rock_layer, sampled):
    """Footprint strength at a vertex, from the raw painted weights.

    The height-blended weights only exist per pixel, so the sink reads the weightmaps directly:
    no interlock, which a vertex spacing of a metre or so would not show anyway.
    """
    base = LAYERS[0][0]
    lines = ['float S = 1.0f;']
    for layer in sampled:
        s = _trample_response(layer)[0]
        if s < 1.0:
            lines.append('S -= saturate(%sW) * %.4f;' % (layer, 1.0 - s))
    base_s = _trample_response(base)[0]
    if base_s < 1.0:
        lines.append('S -= saturate(1.0f - (%s)) * %.4f;'
                     % (' + '.join(l + 'W' for l in sampled) or '0.0f', 1.0 - base_s))
    lines += [
        'float Angle = degrees(acos(saturate(Normal.z)));',
        'S = lerp(saturate(S), %.4f, smoothstep(SlopeStart, max(SlopeEnd, SlopeStart + MOB_EPS), Angle));'
        % _trample_response(rock_layer)[0],
        'return Depth * S;',
    ]
    return '\n'.join(lines)


def build_trample_offset_function():
    """MF_MobTrampleOffset: how far a vertex sinks into a print.

    Its own sample rather than the one MF_MobTrample takes, because this runs in the vertex shader
    where there are no derivatives to pick a mip with, and the pixel stage's tap cannot be reached
    from here without dragging the whole pixel-stage function into the vertex shader with it.
    """
    fn = get_or_create_function(
        'MF_MobTrampleOffset',
        'World position offset for trample: sinks a vertex by how deep the print at it is, faded '
        'out with distance. One vertex tap, and only where an instance turns it on.')

    tex = fn_input(fn, 'Mask', FIT.FUNCTION_INPUT_TEXTURE2D, -1200, -300, 0,
                   description='The render target AMobTrampleVolume draws into')
    wpos = fn_input(fn, 'WorldPos', FIT.FUNCTION_INPUT_VECTOR3, -1200, -200, 1,
                    default=(0.0, 0.0, 0.0))
    centre = fn_input(fn, 'Centre', FIT.FUNCTION_INPUT_VECTOR3, -1200, -140, 2,
                      default=(0.0, 0.0, 0.0))
    extent = fn_input(fn, 'Extent', FIT.FUNCTION_INPUT_VECTOR3, -1200, -80, 3,
                      default=(1000.0, 1000.0, 4.0))
    depth = fn_input(fn, 'Depth', FIT.FUNCTION_INPUT_SCALAR, -1200, -20, 4, default=24.0,
                     description='How far a full strength print sinks, in world units')
    distance = fn_input(fn, 'CameraDistance', FIT.FUNCTION_INPUT_SCALAR, -1200, 40, 5, default=0.0)
    fade_start = fn_input(fn, 'FadeStart', FIT.FUNCTION_INPUT_SCALAR, -1200, 100, 6, default=1500.0)
    fade_length = fn_input(fn, 'FadeLength', FIT.FUNCTION_INPUT_SCALAR, -1200, 160, 7, default=1500.0)

    uv = custom(fn, _CODE_TRAMPLE_VERTEX_UV, CMOT.CMOT_FLOAT2,
                ['WorldPos', 'Centre', 'Extent'], [('OutInside', CMOT.CMOT_FLOAT1)],
                -900, -300, 'Trample coordinates')
    link(wpos, '', uv, 'WorldPos')
    link(centre, '', uv, 'Centre')
    link(extent, '', uv, 'Extent')

    # A vertex shader has no derivatives, so the mip has to be named rather than worked out. The
    # top one: this is a depth being read, not a colour, and a blurred print is a shallower one.
    sample = _fnexpr(fn, unreal.MaterialExpressionTextureSample, -600, -300)
    sample.set_editor_property('sampler_source', unreal.SamplerSourceMode.SSM_CLAMP_WORLD_GROUP_SETTINGS)
    sample.set_editor_property('sampler_type', unreal.MaterialSamplerType.SAMPLERTYPE_MASKS)
    sample.set_editor_property('mip_value_mode', unreal.TextureMipValueMode.TMVM_MIP_LEVEL)
    sample.set_editor_property('const_mip_value', 0.0)
    sample.set_editor_property('automatic_view_mip_bias', False)
    link(tex, '', sample, 'Tex')
    link(uv, '', sample, 'UVs')

    offset = custom(fn, _CODE_TRAMPLE_OFFSET, CMOT.CMOT_FLOAT3,
                    ['Mask', 'Inside', 'Depth', 'CameraDistance', 'FadeStart', 'FadeLength'],
                    [], -300, -300, 'Trample offset')
    link(sample, 'R', offset, 'Mask')
    link(uv, 'OutInside', offset, 'Inside')
    link(depth, '', offset, 'Depth')
    link(distance, '', offset, 'CameraDistance')
    link(fade_start, '', offset, 'FadeStart')
    link(fade_length, '', offset, 'FadeLength')

    link(offset, '', fn_output(fn, 'Offset', 0, -300, 0), '')

    _finish_fn(fn)
    save(fn)
    _log('built MF_MobTrampleOffset')
    return fn


TRAMPLE_CENTRE_PARAM = 'TrampleCentre'
TRAMPLE_EXTENT_PARAM = 'TrampleExtent'


def ensure_trample_parameters():
    """Creates the trample collection if absent and makes sure it carries the volume's bounds.

    A collection rather than parameters on the instance because AMobTrampleVolume has to write
    them at runtime, and a landscape material is not something that can easily be made dynamic.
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


TRAMPLE_MATERIAL_ROOT = '/MobMaterials/Trample'


def ensure_weather_parameters():
    """Creates the weather collection if absent and makes sure it carries what both masters read.

    Point WEATHER_MPC at a collection the project already uses if there is one: each collection
    costs a uniform buffer, so three floats do not deserve their own.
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
    for name, default in (('Wetness', 0.0), ('PuddleAmount', 1.0), (SNOW_PARAM, 0.0)):
        if name in names:
            continue
        p = unreal.CollectionScalarParameter()
        p.set_editor_property('parameter_name', name)
        p.set_editor_property('default_value', float(default))
        existing.append(p)
        added.append(name)

    if added:
        mpc.set_editor_property('scalar_parameters', existing)
        save(mpc)

    if RECIPE is not None and RECIPE.get_editor_property('weather_collection') is None:
        RECIPE.set_editor_property('weather_collection', mpc)
        save(RECIPE)
        _log('recipe now points at %s' % WEATHER_MPC)
    _log('weather parameters ready%s' % (' (added %s)' % ', '.join(added) if added else ''))
    return mpc


def build_trample_assets(size=2048):
    """The render target a volume draws into, and the two materials it draws with.

    Both materials are UI domain because that is the only domain a canvas will draw, and their
    blend modes are the whole mechanism: additive lays prints down, modulate fades them. They hold
    nothing a project owns, so they stay in the plugin; the render target is sized to a place and
    goes beside the master.
    """
    stamp = get_or_create_material(TRAMPLE_MATERIAL_ROOT, 'M_MobTrampleStamp')
    stamp.set_editor_property('material_domain', unreal.MaterialDomain.MD_UI)
    stamp.set_editor_property('blend_mode', unreal.BlendMode.BLEND_ADDITIVE)

    uv = _expr(stamp, unreal.MaterialExpressionTextureCoordinate, -600, 0)
    shape = custom(stamp,
                   'return (1.0f - smoothstep(Inner, 0.5f, length(UV - 0.5f))) * saturate(Strength);',
                   CMOT.CMOT_FLOAT1, ['UV', 'Inner', 'Strength'], [], -300, 0, 'Print')
    link(uv, '', shape, 'UV')
    inner = _param_scalar(stamp, 'Inner', 0.15, 'Print', -600, 100, 0,
                          desc='How much of the print is flat before it falls away to nothing')
    link(inner, '', shape, 'Inner')
    link(_param_scalar(stamp, 'Strength', 1.0, 'Print', -600, 160, 1), '', shape, 'Strength')
    MEL.connect_material_property(shape, '', unreal.MaterialProperty.MP_EMISSIVE_COLOR)

    # Opacity stays at one. An additive canvas draw is colour times alpha, so a shape on both pins
    # lands squared and every print but a full strength one comes out shallower than it asked for.
    opaque = _expr(stamp, unreal.MaterialExpressionConstant, -300, 120)
    opaque.set_editor_property('r', 1.0)
    MEL.connect_material_property(opaque, '', unreal.MaterialProperty.MP_OPACITY)
    MEL.recompile_material(stamp)
    save(stamp)

    fade = get_or_create_material(TRAMPLE_MATERIAL_ROOT, 'M_MobTrampleFade')
    fade.set_editor_property('material_domain', unreal.MaterialDomain.MD_UI)
    fade.set_editor_property('blend_mode', unreal.BlendMode.BLEND_MODULATE)

    retain = _param_scalar(fade, 'Retain', 1.0, 'Fade', -300, 0, 0,
                           desc='What fraction of the depth survives one pass. The volume sets it')
    MEL.connect_material_property(retain, '', unreal.MaterialProperty.MP_EMISSIVE_COLOR)
    MEL.connect_material_property(retain, '', unreal.MaterialProperty.MP_OPACITY)
    MEL.recompile_material(fade)
    save(fade)

    path = ROOT + '/Trample/RT_' + MASTER_NAME + 'Trample'
    if EAL.does_asset_exist(path):
        rt = unreal.load_asset(path)
    else:
        package, _, name = path.rpartition('/')
        rt = _tools().create_asset(name, package, unreal.TextureRenderTarget2D,
                                   unreal.TextureRenderTargetFactoryNew())
    rt.set_editor_property('size_x', size)
    rt.set_editor_property('size_y', size)
    # Eight bits is enough: a print is a depth, and anything below a 255th of one is gone anyway.
    # Only red is ever read, but a single channel target comes back saturated through the canvas,
    # so the other three are the price of a format that draws correctly.
    rt.set_editor_property('render_target_format', unreal.TextureRenderTargetFormat.RTF_RGBA8)
    rt.set_editor_property('address_x', unreal.TextureAddress.TA_CLAMP)
    rt.set_editor_property('address_y', unreal.TextureAddress.TA_CLAMP)
    save(rt)

    _log('built trample assets: %s, and %s' % (TRAMPLE_MATERIAL_ROOT, path))
    return stamp, fade, rt


# ---------------------------------------------------------------------------
# PROJECT INTEGRATION: runtime virtual textures
# ---------------------------------------------------------------------------
#
# Off by default. On, the master gains its runtime virtual texture, physical material and grass
# outputs, which reference assets under the paths configured in this file. Leave it off and the
# material stays self-contained.

BUILD_PROJECT_OUTPUTS = False
#
# An RVT is game data, not plugin data: it is sized to a landscape and referenced by a level.
# Point this at wherever the project keeps its textures.

RVT_DIR = '/Game/Environment/Textures'
RVT_TERRAIN = RVT_DIR + '/RVT_MobTerrain'
RVT_HEIGHT = RVT_DIR + '/RVT_MobTerrainHeight'


def _get_or_create_rvt(path):
    package_path, name = path.rsplit('/', 1)
    if EAL.does_asset_exist(path):
        return unreal.load_asset(path)
    return _tools().create_asset(name, package_path, unreal.RuntimeVirtualTexture,
                                 unreal.RuntimeVirtualTextureFactory())


def build_rvt_assets(tile_count=4, tile_size=2, tile_border=2):
    """The two runtime virtual textures the landscape writes.

    Both values are exponents: 4 and 2 mean 16 tiles of 256 pixels, so 4096 texels across the
    volume. Against L_Hub_Hermitage's 8000 unit landscape that is a shade under 2 cm per texel.
    Raise tile_count by one per doubling of landscape size to hold that density. It is only set on a new
    asset, so a count chosen for a landscape survives generating.
    """
    MT = unreal.RuntimeVirtualTextureMaterialType

    # Named from the paths, which a recipe rewrites: two landscape recipes sharing one pair of
    # runtime virtual textures would have each write over the other's terrain.
    new = not EAL.does_asset_exist(RVT_TERRAIN)
    terrain = _get_or_create_rvt(RVT_TERRAIN)
    terrain.set_editor_property('material_type', MT.BASE_COLOR_NORMAL_ROUGHNESS)
    if new:
        terrain.set_editor_property('tile_count', tile_count)
    terrain.set_editor_property('tile_size', tile_size)
    terrain.set_editor_property('tile_border_size', tile_border)
    terrain.set_editor_property('compress_textures', True)
    save(terrain)

    height = _get_or_create_rvt(RVT_HEIGHT)
    height.set_editor_property('material_type', MT.WORLD_HEIGHT)
    if new:
        height.set_editor_property('tile_count', max(tile_count - 2, 0))
    height.set_editor_property('tile_size', tile_size)
    height.set_editor_property('tile_border_size', tile_border)
    save(height)

    _log('built runtime virtual textures')
    return terrain, height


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


def _param_texture(mat, name, texture, group, x, y, sort=0):
    e = _expr(mat, unreal.MaterialExpressionTextureObjectParameter, x, y)
    e.set_editor_property('parameter_name', name)
    e.set_editor_property('texture', texture)
    e.set_editor_property('group', group)
    e.set_editor_property('sort_priority', sort)
    return e


def _param_static_bool(mat, name, default, group, x, y, sort=0):
    e = _expr(mat, unreal.MaterialExpressionStaticBoolParameter, x, y)
    e.set_editor_property('parameter_name', name)
    e.set_editor_property('default_value', bool(default))
    e.set_editor_property('group', group)
    e.set_editor_property('sort_priority', sort)
    return e


def _fn_call(mat, function_path, x, y):
    e = _expr(mat, unreal.MaterialExpressionMaterialFunctionCall, x, y)
    e.set_editor_property('material_function', unreal.load_asset(function_path))
    return e


def _static_switch(mat, name, group, true_src, true_out, false_src, false_out, x, y, default=True):
    """One branch of a static switch. Several sharing a name are one switch to the instance."""
    e = _expr(mat, unreal.MaterialExpressionStaticSwitchParameter, x, y)
    e.set_editor_property('parameter_name', name)
    e.set_editor_property('default_value', bool(default))
    e.set_editor_property('group', group)
    link(true_src, true_out, e, 'True')
    link(false_src, false_out, e, 'False')
    return e


def _mask3(mat, src, src_out, x, y):
    """RGB of a four component source. A collection parameter is always a float4."""
    e = _expr(mat, unreal.MaterialExpressionComponentMask, x, y)
    e.set_editor_property('r', True)
    e.set_editor_property('g', True)
    e.set_editor_property('b', True)
    e.set_editor_property('a', False)
    link(src, src_out, e, '')
    return e


def _constant(mat, value, x, y):
    e = _expr(mat, unreal.MaterialExpressionConstant, x, y)
    e.set_editor_property('r', float(value))
    return e


_ATTR_PINS = ['BaseColor', 'Normal', 'Roughness', 'Cavity', 'Height']

# Controls the master owns rather than the layer function.
_WEIGHT_CONTROLS = [
    ('SlopeMin', 30.0), ('SlopeMax', 55.0), ('SlopeAmount', 0.0),
    ('AltitudeMin', -100000.0), ('AltitudeMax', 100000.0),
    ('AltitudeFeather', 200.0), ('AltitudeAmount', 0.0),
]


def _build_layer_block(mat, layer, x, y, shared, layer_fn, weight_fn, sampled_weight=True,
                       layer_index=0):
    """One paint layer: texture parameters, controls, the layer function and its masked weight."""
    call = _fn_call(mat, layer_fn, x + 900, y)

    if TEXTURE_ARRAYS:
        for pin in ('BC', 'NRM', 'HRC'):
            link(shared['arrays'][pin], '', call, pin)
        index = _expr(mat, unreal.MaterialExpressionConstant, x, y)
        index.set_editor_property('r', float(layer_index))
        link(index, '', call, 'LayerIndex')
    else:
        # Sorted the way the names sort, so the instance lists them in the order the content
        # browser does and assigning a set is top to bottom rather than a hunt.
        for pin, default_path, sort in (('BC', BASE_TEX_BC, 0),
                                        ('HRC', BASE_TEX_HRC, 1),
                                        ('NRM', BASE_TEX_NRM, 2)):
            tex = _param_texture(mat, '%s_%s' % (layer, pin), unreal.load_asset(default_path),
                                 layer, x, y + 90 * sort, sort)
            link(tex, '', call, pin)
    link(shared['uv'], '', call, 'UV')
    link(shared['macro'], 'R', call, 'MacroNoise')
    link(shared['fade'], '', call, 'DistanceFade')

    yy = y + 190
    for name, in_type, default, sort, _desc in _LAYER_CONTROLS:
        if name == 'UVOffset':
            u = _param_scalar(mat, layer + '_UVOffsetU', 0.0, layer, x, yy, sort)
            v = _param_scalar(mat, layer + '_UVOffsetV', 0.0, layer, x, yy + 50, sort)
            ap = _expr(mat, unreal.MaterialExpressionAppendVector, x + 400, yy)
            link(u, '', ap, 'A')
            link(v, '', ap, 'B')
            link(ap, '', call, 'UVOffset')
            yy += 100
        elif in_type == FIT.FUNCTION_INPUT_VECTOR3:
            link(_param_vector(mat, layer + '_' + name, default, layer, x, yy, sort), '', call, name)
            yy += 50
        else:
            link(_param_scalar(mat, layer + '_' + name, default, layer, x, yy, sort), '', call, name)
            yy += 50

    link(_param_static_bool(mat, layer + '_HexTiling', False, layer, x, yy, 70), '', call, 'bHexTiling')
    link(_param_static_bool(mat, layer + '_DualScale', True, layer, x, yy + 50, 71), '', call, 'bDualScale')

    weight = None
    if sampled_weight:
        sample = _expr(
            mat, unreal.MaterialExpressionLandscapeLayerSample, x, y - 140)
        sample.set_editor_property('parameter_name', layer)
        sample.set_editor_property('preview_weight', 0.0)

        weight = _fn_call(mat, weight_fn, x + 900, y - 140)
        link(sample, '', weight, 'RawWeight')
        link(shared['normal'], '', weight, 'WorldNormal')
        link(shared['worldz'], '', weight, 'WorldZ')
        wy = y - 140
        for name, default in _WEIGHT_CONTROLS:
            link(_param_scalar(mat, layer + '_' + name, default, layer, x + 400, wy, 80), '', weight, name)
            wy += 50

    return call, weight


# Generated with one input per non-base layer; the names are the layer names.
_CODE_BASE_WEIGHT = """
float Painted = %s;
return max(Base, 1.0f - saturate(Painted));
"""


_CODE_EDGE_NOISE = """
OutLayers = Shaped > 0.5f ? MobFacetNoise(WorldPosition.xy, FacetSize) * min(saturate(FacetAmount), 0.95f) : 0.0f;
return OutLayers.x;
"""

# The noise leans each layer its own way before they are compared, which is what moves an edge. Every
# step is continuous, so three layers meet at a point without a seam between them.
_CODE_SHAPED_WEIGHTS = """
float W[%(count)d] = { %(inputs)s };
if (Shaped > 0.5f)
{
    static const float2 Lean[%(count)d] = { %(leans)s };
    float Leaned[%(count)d];
    float Total = 0.0f;
    float Top = 0.0f;
    float Pixel = 0.0f;
    int First = 0;
    [unroll] for (int i = 0; i < %(count)d; ++i)
    {
        // Eased in from no paint, so noise never brings up a layer that isn't there.
        Leaned[i] = W[i] + dot(LayerNoise, Lean[i]) * 0.7f * saturate(W[i] * 4.0f);
        Total += W[i];
        Pixel = max(Pixel, fwidth(Leaned[i]));
        if (Leaned[i] > Top)
        {
            Top = Leaned[i];
            First = i;
        }
    }

    // Layers within Band of the strongest share the pixel.
    float Band = max(max(clamp(Pixel, MOB_EPS, 0.25f), Softness), (1.0f - saturate(Amount)) * 0.5f);
    float HeldTotal = 0.0f;
    float Held[%(count)d];
    [unroll] for (int j = 0; j < %(count)d; ++j)
    {
        Held[j] = W[j] > 0.0f ? max(Leaned[j] - Top + Band, 0.0f) : 0.0f;
        HeldTotal += Held[j];
    }
    [unroll] for (int k = 0; k < %(count)d; ++k)
    {
        W[k] = lerp(W[k] / max(Total, MOB_EPS), Held[k] / max(HeldTotal, MOB_EPS), saturate(Amount));
    }
%(border)s}
%(outputs)s
return W[0];
"""

# Reach is 0 at an edge and 1 where its border ends. The border layer's own height is what is cut, so a
# piece shows whole or not at all.
_CODE_BORDER = """
    if (Border > 0.5f)
    {
        static const int Bordered[%(count)d] = { %(flags)s };
        const int BorderIndex = %(index)d;
        float Reach = 1.0f;
        float Rock = 0.0f;
        [unroll] for (int r = 0; r < %(count)d; ++r)
        {
            Rock = Bordered[r] ? max(Rock, Leaned[r]) : Rock;
        }

        const bool OpenGround = !Bordered[First] && First != BorderIndex;
        if (OpenGround && Rock > 0.01f)
        {
            Reach = (Top - Rock) / max(BorderWidth, 0.01f);
        }
%(slope)s
        // The layer's height contrast is for blending, and squeezed heights would never reach the cut.
        float Piece = saturate(BorderHeight / max(BorderContrast, 0.05f));
        float Show = MobCutEdge(Piece - lerp(1.0f - BorderFill, 1.0f, saturate(Reach * Reach)), 0.0f);
        // Whole pieces from halfway up, since a half faded stone reads as a mistake
        Show *= Reach < 1.0f ? saturate(Amount * 2.0f) : 0.0f;
        [unroll] for (int b = 0; b < %(count)d; ++b)
        {
            W[b] = lerp(W[b], b == BorderIndex ? 1.0f : 0.0f, Show);
        }
    }
"""

# Slope rock is laid over the paint later, so its border has to come from the slope itself.
_CODE_SLOPE_BORDER = """
        // In degrees from the angle the rock is cut at, since the ground rises to it within a step or two.
        float Angle = degrees(acos(clamp(WorldNormal.z, -1.0f, 1.0f)));
        float CutAngle = max((SlopeStart + SlopeEnd - EdgeNoise * (SlopeEnd - SlopeStart)) * 0.5f, 1.0f);
        if (Angle < CutAngle && OpenGround)
        {
            // How far off that angle is at the rate the ground is steepening. A hill never gets there.
            float Rise = max(abs(ddx(Angle)) / max(length(ddx(WorldPosition)), MOB_EPS),
                             abs(ddy(Angle)) / max(length(ddy(WorldPosition)), MOB_EPS));
            float Away = (CutAngle - Angle) / max(Rise, MOB_EPS);
            float Steepness = 1.0f - Angle / CutAngle;
            Reach = min(Reach, max(Steepness, Away / 200.0f) / max(BorderWidth, 0.01f));
        }
"""


def _include_edge(node):
    node.set_editor_property('include_file_paths',
                             INCLUDES + ['/MobMaterials/Public/MobLandscapeEdge.ush'])


def shaped_switch(create, name='bShapedEdges'):
    """1 where the switch is on, else 0. `create` makes a node of a class at x, y in a material or function."""
    switch = create(unreal.MaterialExpressionStaticSwitchParameter, -1900, -1000)
    switch.set_editor_property('parameter_name', name)
    switch.set_editor_property('default_value', True)
    switch.set_editor_property('group', 'Shaped Edges')
    for pin, value in (('True', 1.0), ('False', 0.0)):
        constant = create(unreal.MaterialExpressionConstant, -2100, -1000 + int(60 * value))
        constant.set_editor_property('r', value)
        link(constant, '', switch, pin)
    return switch


def shaped_controls(create):
    """The Shaped Edges scalars by name. Any function that declares them again shares the instance's values."""
    controls = {}
    for i, (name, default, desc) in enumerate(SHAPED_EDGE_CONTROLS):
        e = create(unreal.MaterialExpressionScalarParameter, -2100, -860 + 60 * i)
        for key, value in (('parameter_name', 'ShapedEdges_' + name), ('default_value', default),
                           ('group', 'Shaped Edges'), ('sort_priority', i), ('desc', desc)):
            e.set_editor_property(key, value)
        controls[name] = e
    return controls


def edge_noise_node(owner, wpos, shaped, controls):
    """The facet noise every shaped edge on the terrain is pushed by."""
    node = custom(owner, _CODE_EDGE_NOISE, CMOT.CMOT_FLOAT1,
                  ['Shaped', 'WorldPosition', 'FacetSize', 'FacetAmount'],
                  [('OutLayers', CMOT.CMOT_FLOAT2)], -1700, -860, 'Facet noise')
    _include_edge(node)
    link(shaped, '', node, 'Shaped')
    link(wpos, '', node, 'WorldPosition')
    link(controls['FacetSize'], '', node, 'FacetSize')
    link(controls['FacetAmount'], '', node, 'FacetAmount')
    return node


def _rock_layer():
    """The layer slope rock uses: the one named Rock, else the last."""
    return next((layer for layer, _s, _p in LAYERS if layer.lower() == 'rock'), LAYERS[-1][0])


def _shape_weights(mat, weights, shaped, noise, controls, blocks, wnormal, wpos):
    """Cuts the paint weights, (node, output) in layer order, so one layer holds each pixel."""
    names = [layer for layer, _s, _p in LAYERS]
    border = ''
    extra = {}
    if BORDER_LAYER and BORDERED_LAYERS:
        def create(cls, ex, ey):
            return _expr(mat, cls, ex, ey)
        on_slopes = _rock_layer() in BORDERED_LAYERS
        border = _CODE_BORDER % {
            'count': len(names), 'index': names.index(BORDER_LAYER),
            'flags': ', '.join('1' if n in BORDERED_LAYERS else '0' for n in names),
            'slope': _CODE_SLOPE_BORDER if on_slopes else ''}
        extra['Border'] = (shaped_switch(create, 'bEdgeBorder'), '')
        extra['BorderHeight'] = (blocks[BORDER_LAYER][0], 'Height')
        contrast = next(c for c in _LAYER_CONTROLS if c[0] == 'HeightContrast')
        extra['BorderContrast'] = (_param_scalar(mat, BORDER_LAYER + '_HeightContrast', contrast[2], BORDER_LAYER,
                                                 -1700, -1260, contrast[3]), '')
        for i, (name, default, desc) in enumerate(BORDER_CONTROLS):
            extra['Border' + name] = (_param_scalar(mat, 'EdgeBorder_' + name, default, 'Shaped Edges',
                                                    -1700, -1200 + 60 * i, 10 + i, desc=desc), '')
        if on_slopes:
            extra['WorldNormal'] = (wnormal, '')
            extra['WorldPosition'] = (wpos, '')
            for name, default in (('SlopeStart', 32.0), ('SlopeEnd', 55.0)):
                extra[name] = (_param_scalar(mat, 'SlopeRock_' + name, default, 'Slope Rock', -1700, -1300), '')

    # Spread round the circle by the golden angle, so any two layers lean different ways
    leans = ', '.join('float2(%.4ff, %.4ff)' % (math.cos(2.39996 * i), math.sin(2.39996 * i))
                      for i in range(len(names)))
    code = _CODE_SHAPED_WEIGHTS % {
        'count': len(names), 'inputs': ', '.join(names), 'border': border, 'leans': leans,
        'outputs': '\n'.join('Out%s = W[%d];' % (n, i) for i, n in enumerate(names) if i)}
    node = custom(mat, code, CMOT.CMOT_FLOAT1, names + ['Shaped', 'EdgeNoise', 'LayerNoise', 'Softness', 'Amount'] + list(extra),
                  [('Out' + n, CMOT.CMOT_FLOAT1) for n in names[1:]], -1500, -900, 'Shaped layer weights')
    _include_edge(node)
    for name, (src, out) in zip(names, weights):
        link(src, out, node, name)
    link(shaped, '', node, 'Shaped')
    link(noise, '', node, 'EdgeNoise')
    link(noise, 'OutLayers', node, 'LayerNoise')
    link(controls['Softness'], '', node, 'Softness')
    link(controls['Amount'], '', node, 'Amount')
    for name, (src, out) in extra.items():
        link(src, out, node, name)
    return [(node, 'Out' + n if i else '') for i, n in enumerate(names)]


_CODE_DEBUG = """
// Terrain has no transmission: the blue channel of a landscape layer is cavity, not a thickness.
return MobDebugView((int)Mode, Weights, Cavity, Normal, Wetness, Height, VertexColour,
                    Trample, Accumulation, 0.0f) * max(Exposure, 0.0f);
"""

DEBUG_ENUM = '/Script/MobMaterials.EMobDebugView'

DEBUG_MODE_DESC = (
    'Which intermediate to draw instead of the terrain. Only read when Debug is on.\n\n'
    'Layer weights are the ones worth looking at first: a weight that is wrong reads as a texture '
    'choice in the final image, so there is nothing else to see it in.'
)

DEBUG_SWITCH_DESC = (
    'Draws Debug Mode over the terrain instead of shading it. Off costs nothing: the whole debug '
    'branch is compiled out.'
)

DEBUG_EXPOSURE_DESC = (
    'Scales the debug view before it is drawn. Several of these are near white on their own - a '
    'height that never leaves the top of its range, a weight sitting at one - and turning this '
    'down is what brings the variation in them back into a range the eye can read.'
)

_CODE_GLOBAL_GRADE = """
float3 Col = MobApplyHSV(BaseColor, GlobalHue, GlobalSaturation, GlobalValue) * GlobalTint;
Col = lerp(Col, dot(Col, float3(0.299f, 0.587f, 0.114f)).xxx, saturate(DistanceDesaturation * DistanceFade));
Col = lerp(Col, DistanceColor, saturate(DistanceColorAmount * DistanceFade));

// Cavity lands here rather than on the AO pin: it darkens the albedo and takes the sheen out of
// the crevices, which is what micro shadowing actually does, and it cannot double with whatever
// occlusion the renderer is already applying.
Col = MobApplyCavity(Col, Cavity, CavityColorAmount);

OutNormal = MobFlattenNormal(Normal, saturate(GlobalNormalFlatten));
OutRoughness = saturate(max(Roughness, GlobalRoughnessMin));
OutSpecular = saturate(Specular * lerp(1.0f, Cavity, saturate(CavitySpecularAmount)));
return max(Col, 0.0f);
"""



def _read_cached_ground(mat, terrain_rvt, ground, slope_mask, wnormal):
    """The blended ground read back from its runtime virtual texture where bUseRVT is on, so no layer is sampled.

    The texture has no room for cavity or height, so weather and footprints see an even surface there: they still
    come and go, without puddles gathering in the gaps between stones. The slope rock mask comes from the angle
    alone, since its own node samples the rock layer.
    """
    sample = _expr(mat, unreal.MaterialExpressionRuntimeVirtualTextureSample, -150, -900)
    sample.set_editor_property('virtual_texture', terrain_rvt)
    sample.set_editor_property('material_type', unreal.RuntimeVirtualTextureMaterialType.BASE_COLOR_NORMAL_ROUGHNESS)
    even = _constant(mat, 0.5, -150, -500)

    read = {}
    for i, pin in enumerate(_ATTR_PINS):
        cached = (even, '') if pin in ('Cavity', 'Height') else (sample, pin)
        read[pin] = (_static_switch(mat, 'bUseRVT', 'Global', cached[0], cached[1], ground[pin][0], ground[pin][1],
                                    0, -900 + 100 * i), '')

    angle = custom(mat, 'return MobSlopeMask(WorldNormal, SlopeStart, SlopeEnd);', CMOT.CMOT_FLOAT1,
                   ['WorldNormal', 'SlopeStart', 'SlopeEnd'], [], -150, -300, 'Slope rock by angle')
    link(wnormal, '', angle, 'WorldNormal')
    for name, default in (('SlopeStart', 32.0), ('SlopeEnd', 55.0)):
        link(_param_scalar(mat, 'SlopeRock_' + name, default, 'Slope Rock', -300, -300), '', angle, name)
    return read, (_static_switch(mat, 'bUseRVT', 'Global', angle, '', slope_mask[0], slope_mask[1], 0, -300), '')


def _landscape_debug(mat, blocks, acc, colour_src, normal_src, wet, trample, accumulation):
    """Routes a debug view over the finished terrain.

    The weights come from the first three paint layers rather than the blend, because a landscape
    blend is a chain of pairs and there is no single place holding a triple. Three is enough to
    read: it is the transitions between neighbouring layers that go wrong, not layer nine alone.
    """
    names = [layer for layer, _s, _p in LAYERS[:3]]
    weights = []
    for layer in names:
        weights.append((blocks[layer][1], 'Weight'))
    while len(weights) < 3:
        zero = _expr(mat, unreal.MaterialExpressionConstant, 1400, 1400)
        zero.set_editor_property('r', 0.0)
        weights.append((zero, ''))

    rg = _expr(mat, unreal.MaterialExpressionAppendVector, 1500, 1300)
    link(weights[0][0], weights[0][1], rg, 'A')
    link(weights[1][0], weights[1][1], rg, 'B')
    rgb = _expr(mat, unreal.MaterialExpressionAppendVector, 1600, 1300)
    link(rg, '', rgb, 'A')
    link(weights[2][0], weights[2][1], rgb, 'B')

    vcol = _expr(mat, unreal.MaterialExpressionVertexColor, 1400, 1500)

    dbg = custom(mat, _CODE_DEBUG, CMOT.CMOT_FLOAT3,
                 ['Mode', 'Weights', 'Cavity', 'Normal', 'Wetness', 'Height', 'VertexColour',
                  'Trample', 'Accumulation', 'Exposure'],
                 [], 1700, 1300, 'Debug view')
    link(_param_scalar(mat, 'DebugMode', 1.0, 'Debug', 1400, 1200, 1,
                       desc=DEBUG_MODE_DESC, enum=DEBUG_ENUM), '', dbg, 'Mode')
    link(_param_scalar(mat, 'DebugExposure', 1.0, 'Debug', 1400, 1250, 2,
                       desc=DEBUG_EXPOSURE_DESC), '', dbg, 'Exposure')
    link(rgb, '', dbg, 'Weights')
    link(acc['Cavity'][0], acc['Cavity'][1], dbg, 'Cavity')
    link(acc['Normal'][0], acc['Normal'][1], dbg, 'Normal')
    link(wet, 'Mask', dbg, 'Wetness')
    link(acc['Height'][0], acc['Height'][1], dbg, 'Height')
    link(vcol, '', dbg, 'VertexColour')
    link(trample[0] if trample else _constant(mat, 0.0, 1400, 1600), trample[1] if trample else '',
         dbg, 'Trample')
    link(accumulation[0] if accumulation else _constant(mat, 0.0, 1400, 1650),
         accumulation[1] if accumulation else '', dbg, 'Accumulation')

    black = _expr(mat, unreal.MaterialExpressionConstant3Vector, 1700, 1450)
    black.set_editor_property('constant', unreal.LinearColor(0.0, 0.0, 0.0, 1.0))

    # Terrain has no emissive to borrow, so the view goes to base colour with the normal flattened:
    # an unlit read is the point, and a flat normal is the closest this gets to one.
    flat = _expr(mat, unreal.MaterialExpressionConstant3Vector, 1700, 1550)
    flat.set_editor_property('constant', unreal.LinearColor(0.0, 0.0, 1.0, 1.0))

    sw_c = _expr(mat, unreal.MaterialExpressionStaticSwitchParameter, 1900, 1300)
    sw_c.set_editor_property('parameter_name', 'bDebug')
    sw_c.set_editor_property('group', 'Debug')
    sw_c.set_editor_property('desc', DEBUG_SWITCH_DESC)
    link(dbg, '', sw_c, 'True')
    link(colour_src[0], colour_src[1], sw_c, 'False')

    sw_n = _expr(mat, unreal.MaterialExpressionStaticSwitchParameter, 1900, 1450)
    sw_n.set_editor_property('parameter_name', 'bDebug')
    sw_n.set_editor_property('group', 'Debug')
    sw_n.set_editor_property('desc', DEBUG_SWITCH_DESC)
    link(flat, '', sw_n, 'True')
    link(normal_src[0], normal_src[1], sw_n, 'False')

    return sw_c, sw_n


def _connect_landscape_outputs(mat, sig):
    """Drives the material pins from the signals as they left the last hook point.

    Emissive and the opacity mask are seeded rather than connected: terrain has neither, so they
    reach a pin only when a hook writes one, and an unhooked master compiles exactly as before.
    """
    MP = unreal.MaterialProperty
    for name, prop in (('BaseColor', MP.MP_BASE_COLOR), ('Normal', MP.MP_NORMAL),
                       ('Roughness', MP.MP_ROUGHNESS), ('Specular', MP.MP_SPECULAR)):
        MEL.connect_material_property(sig[name][0], sig[name][1], prop)

    for name, prop in (('Emissive', MP.MP_EMISSIVE_COLOR), ('OpacityMask', MP.MP_OPACITY_MASK)):
        entry = sig.get(name)
        if entry is not None and entry[0] is not _SEEDS.get(name):
            MEL.connect_material_property(entry[0], entry[1], prop)


# What a hook replaces when it writes a pin terrain does not otherwise have. Identity is the test,
# so the seed itself never reaches a pin.
_SEEDS = {}


def _seed_optional_outputs(mat, sig):
    """Gives Emissive and the opacity mask something for a hook to replace."""
    _SEEDS.clear()
    black = _expr(mat, unreal.MaterialExpressionConstant3Vector, 1700, -2000)
    black.set_editor_property('constant', unreal.LinearColor(0.0, 0.0, 0.0, 1.0))
    white = _expr(mat, unreal.MaterialExpressionConstant, 1700, -1950)
    white.set_editor_property('r', 1.0)
    _SEEDS['Emissive'] = black
    _SEEDS['OpacityMask'] = white
    sig['Emissive'] = (black, '')
    sig['OpacityMask'] = (white, '')
    return sig


def build_master_material():
    """M_MobLandscape.

    The blend is a chain of MF_MobHeightBlendPair rather than a LandscapeLayerBlend, because a
    blend node exposes no weight to mask and this material has to gate layers by slope and
    altitude. LandscapeLayerSample registers the layer names with the landscape editor just the
    same.
    """
    # No landscape usage flag exists in UE5; the landscape vertex factory permutation comes from
    # the material being assigned to a landscape.
    mat = get_or_create_material(ROOT, 'M_' + MASTER_NAME)
    mat.set_editor_property('two_sided', False)

    noise_tex = unreal.load_asset(BASE_TEX_HRC)
    layer_fn = FN_ROOT + '/MF_MobLandscapeLayer'
    weight_fn = FN_ROOT + '/MF_MobLayerWeight'

    # --- shared inputs ----------------------------------------------------
    coords = _expr(mat, unreal.MaterialExpressionLandscapeLayerCoords, -3400, -1200)
    coords.set_editor_property('mapping_scale', 1.0)

    wnormal = _expr(mat, unreal.MaterialExpressionVertexNormalWS, -3400, -1100)

    wpos = _expr(mat, unreal.MaterialExpressionWorldPosition, -3400, -1000)
    worldz = _expr(mat, unreal.MaterialExpressionComponentMask, -3200, -1000)
    worldz.set_editor_property('r', False)
    worldz.set_editor_property('g', False)
    worldz.set_editor_property('b', True)
    worldz.set_editor_property('a', False)
    link(wpos, '', worldz, '')

    depth = _expr(mat, unreal.MaterialExpressionPixelDepth, -3400, -900)
    fade = custom(mat, 'return MobDistanceFade(Depth, Start, Falloff);', CMOT.CMOT_FLOAT1,
                  ['Depth', 'Start', 'Falloff'], [], -3000, -900, 'Distance fade')
    link(depth, '', fade, 'Depth')
    link(_param_scalar(mat, 'DistanceFadeStart', 3000.0, 'Global', -3400, -830), '', fade, 'Start')
    link(_param_scalar(mat, 'DistanceFadeFalloff', 8000.0, 'Global', -3400, -780), '', fade, 'Falloff')

    # One macro-variation fetch for the whole material rather than one per layer.
    macro_scale = _param_scalar(mat, 'MacroNoiseScale', 0.012, 'Global', -3400, -700)
    macro_uv = _expr(mat, unreal.MaterialExpressionMultiply, -3200, -700)
    link(coords, '', macro_uv, 'A')
    link(macro_scale, '', macro_uv, 'B')
    macro_tex = _expr(mat, unreal.MaterialExpressionTextureSampleParameter2D, -3000, -700)
    macro_tex.set_editor_property('parameter_name', 'MacroNoiseTexture')
    macro_tex.set_editor_property('texture', noise_tex)
    macro_tex.set_editor_property('sampler_source', unreal.SamplerSourceMode.SSM_WRAP_WORLD_GROUP_SETTINGS)
    macro_tex.set_editor_property('sampler_type', unreal.MaterialSamplerType.SAMPLERTYPE_MASKS)
    link(macro_uv, '', macro_tex, 'UVs')

    sun = _param_vector(mat, 'SunDirection', (0.0, 0.35, -0.94), 'Global', -3400, -620)

    shared = {'uv': coords, 'normal': wnormal, 'worldz': worldz,
              'fade': fade, 'macro': macro_tex, 'sun': sun}

    if TEXTURE_ARRAYS:
        # Three texture objects for the whole material, whatever the layer count. Sliced in the
        # order mob_arrays packs them, which is the recipe's layer order with moss last.
        shared['arrays'] = {}
        for i, (pin, default_path) in enumerate((('BC', BASE_TEX_BC), ('NRM', BASE_TEX_NRM),
                                                 ('HRC', BASE_TEX_HRC))):
            path = '%s/TA_%s_%s' % (ROOT, MASTER_NAME, pin)
            array = unreal.load_asset(path) or unreal.load_asset(default_path)
            shared['arrays'][pin] = _param_texture(mat, 'Layers_' + pin, array,
                                                   'Global', -3400, -560 + 60 * i, i)

    # --- paint layers -----------------------------------------------------
    blocks = {}
    x = -2600
    y = -400
    for index, (layer, _st, _pm) in enumerate(LAYERS):
        blocks[layer] = _build_layer_block(mat, layer, x, y, shared, layer_fn, weight_fn,
                                           layer_index=index)
        y += 2200

    # Moss and wetness are overlays: they sample like a layer but their weight is a painted
    # alpha rather than a weight-blended one, so they do not compete for the normalised weight.
    moss_call, _ = _build_layer_block(mat, 'Moss', x, y, shared, layer_fn, weight_fn,
                                      sampled_weight=False, layer_index=len(LAYERS))
    y += 2200
    moss_paint = _expr(mat, unreal.MaterialExpressionLandscapeLayerSample, x, y)
    moss_paint.set_editor_property('parameter_name', 'Moss')
    moss_paint.set_editor_property('preview_weight', 0.0)
    wet_paint = _expr(mat, unreal.MaterialExpressionLandscapeLayerSample, x, y + 100)
    wet_paint.set_editor_property('parameter_name', 'Wetness')
    wet_paint.set_editor_property('preview_weight', 0.0)

    # --- fold the layers together ----------------------------------------
    first_call, first_weight = blocks[LAYERS[0][0]]
    acc = {p: (first_call, p) for p in _ATTR_PINS}
    acc_weight = (first_weight, 'Weight')

    # The first layer is the base: it holds whatever weight the painted layers leave behind.
    # Without this, untouched ground shows the base layer at a painted weight of zero, so the
    # first brush stroke blends against nothing and lands as a hard edge.
    other_pins = [layer for layer, _s, _p in LAYERS[1:]]
    base_weight = custom(mat, _CODE_BASE_WEIGHT % ' + '.join(other_pins), CMOT.CMOT_FLOAT1,
                         ['Base'] + other_pins, [], -1600, -700, 'Base layer weight')
    link(first_weight, 'Weight', base_weight, 'Base')
    for layer in other_pins:
        link(blocks[layer][1], 'Weight', base_weight, layer)
    layer_weights = [(base_weight, '')] + [(blocks[layer][1], 'Weight') for layer in other_pins]

    # Both blend controls are shared by every transition, so the whole terrain reads the same.
    blend_contrast = _param_scalar(mat, 'BlendHeightContrast', 0.5, 'Blending', -1600, -600)
    blend_amount = _param_scalar(mat, 'BlendHeightAmount', 0.35, 'Blending', -1600, -540)

    shaped = edge_noise = edge_controls = None
    if INCLUDE_SHAPED_EDGES and len(LAYERS) > 1:
        def create(cls, ex, ey):
            return _expr(mat, cls, ex, ey)
        shaped = shaped_switch(create)
        edge_controls = shaped_controls(create)
        edge_noise = edge_noise_node(mat, wpos, shaped, edge_controls)
        layer_weights = _shape_weights(mat, layer_weights, shaped, edge_noise, edge_controls,
                                       blocks, wnormal, wpos)
        # At a full cut, height would let a tall layer show through where its weight is zero.
        interlock = _expr(mat, unreal.MaterialExpressionLinearInterpolate, -1600, -480)
        link(blend_amount, '', interlock, 'A')
        link(_constant(mat, 0.0, -1700, -480), '', interlock, 'B')
        link(edge_controls['Amount'], '', interlock, 'Alpha')
        blend_amount = _static_switch(mat, 'bShapedEdges', 'Shaped Edges', interlock, '',
                                      blend_amount, '', -1500, -540)
    acc_weight = layer_weights[0]

    bx = -1400
    by = -400
    for index, (layer, _st, _pm) in enumerate(LAYERS[1:], 1):
        call, _ = blocks[layer]
        pair = _fn_call(mat, FN_ROOT + '/MF_MobHeightBlendPair', bx, by)
        for pin in _ATTR_PINS:
            src, out = acc[pin]
            link(src, out, pair, pin + 'A')
            link(call, pin, pair, pin + 'B')
        link(acc_weight[0], acc_weight[1], pair, 'WeightA')
        link(layer_weights[index][0], layer_weights[index][1], pair, 'WeightB')
        link(blend_contrast, '', pair, 'Contrast')
        link(blend_amount, '', pair, 'HeightAmount')
        acc = {p: (pair, p) for p in _ATTR_PINS}
        acc_weight = (pair, 'Weight')
        by += 400

    # --- hook signals -----------------------------------------------------
    # What a project's own material functions may read and replace, carried down the chain so a
    # function spliced in at one point is seen by everything after it. See EMobMaterialHookPoint.
    sig = {'UV': (coords, ''), 'WorldPosition': (wpos, ''), 'WorldNormal': (wnormal, ''),
           'PixelDepth': (depth, ''), 'Weights': acc_weight}
    sig.update({pin: acc[pin] for pin in _ATTR_PINS})
    sig = mob_hooks.apply(mat, mob_hooks.LAYERS, sig, -1000, -1800)
    acc = {pin: sig[pin] for pin in _ATTR_PINS}

    # --- slope rock -------------------------------------------------------
    # Slope rock takes over from whatever is painted past an angle, so it needs a layer to take
    # over with. A layer named Rock is the intent; the last one is the fallback, because the
    # alternative is a recipe that cannot be generated at all.
    rock_layer = _rock_layer()
    if rock_layer != 'Rock':
        _log('no layer named Rock - slope rock will use %s' % rock_layer)
    rock_call, _ = blocks[rock_layer]
    slope = _fn_call(mat, FN_ROOT + '/MF_MobSlopeRock', -600, -400)
    for pin in _ATTR_PINS:
        src, out = acc[pin]
        link(src, out, slope, pin)
        link(rock_call, pin, slope, pin + 'Rock')
    link(wnormal, '', slope, 'WorldNormal')
    link(macro_tex, 'R', slope, 'MacroNoise')
    for name, default in (('SlopeStart', 32.0), ('SlopeEnd', 55.0),
                          ('HeightContrast', 0.5), ('HeightAmount', 0.5), ('NoiseAmount', 0.15)):
        link(_param_scalar(mat, 'SlopeRock_' + name, default, 'Slope Rock', -900, -400 + 50 * len(name)),
             '', slope, name)
    if shaped is not None:
        link(shaped, '', slope, 'Shaped')
        link(edge_noise, '', slope, 'EdgeNoise')
        link(edge_controls['Softness'], '', slope, 'EdgeSoftness')
        link(edge_controls['Amount'], '', slope, 'EdgeAmount')
    acc = {p: (slope, p) for p in _ATTR_PINS}

    # --- moss -------------------------------------------------------------
    moss = _fn_call(mat, FN_ROOT + '/MF_MobTerrainMoss', -300, -400)
    for pin in _ATTR_PINS:
        src, out = acc[pin]
        link(src, out, moss, pin)
        link(moss_call, pin, moss, pin + 'Moss')
    link(wnormal, '', moss, 'WorldNormal')
    link(sun, '', moss, 'SunDirection')
    link(macro_tex, 'R', moss, 'MacroNoise')
    link(moss_paint, '', moss, 'PaintWeight')
    moss_defaults = [('Amount', 0.0), ('SlopeMin', 20.0), ('SlopeMax', 60.0), ('SlopeFavour', 1.0),
                     ('SlopeAmount', 1.0), ('CavityBias', 0.0), ('CavityContrast', 1.5),
                     ('CavityAmount', 1.0), ('ShadeSoftness', 0.5), ('ShadeAmount', 1.0),
                     ('NoiseBias', 0.5), ('NoiseContrast', 2.0), ('NoiseAmount', 1.0),
                     ('HeightContrast', 0.4), ('HeightAmount', 0.4)]
    my = -400
    for name, default in moss_defaults:
        link(_param_scalar(mat, 'Moss_' + name, default, 'Moss', -600, my), '', moss, name)
        my += 50
    acc = {p: (moss, p) for p in _ATTR_PINS}

    # Terrain has no per-instance stage, so the point that means "dressed, before the weather"
    # lands here: after the slope rock and the moss, with nothing wet or covered yet.
    sig.update({pin: acc[pin] for pin in _ATTR_PINS})
    sig = mob_hooks.apply(mat, mob_hooks.INSTANCE, sig, -150, -1800)
    acc = {pin: sig[pin] for pin in _ATTR_PINS}

    # --- cached ground ----------------------------------------------------
    ground = dict(acc)
    slope_mask = (slope, 'Mask')
    if BUILD_PROJECT_OUTPUTS:
        terrain_rvt, _height_rvt = build_rvt_assets()
        acc, slope_mask = _read_cached_ground(mat, terrain_rvt, ground, slope_mask, wnormal)

    # --- wetness ----------------------------------------------------------
    wet = _fn_call(mat, FN_ROOT + '/MF_MobTerrainWetness', 0, -400)
    for pin in _ATTR_PINS:
        src, out = acc[pin]
        link(src, out, wet, pin)
    link(wet_paint, '', wet, 'PaintWeight')
    # Rain is weather, so it comes from the collection and the terrain gets wet with everything on it.
    # Wetness_Amount is a floor under it, for ground that is damp whatever the weather.
    ensure_weather_parameters()
    rain = {}
    for i, param in enumerate(('Wetness', 'PuddleAmount')):
        rain[param] = _expr(mat, unreal.MaterialExpressionCollectionParameter, -600, -700 + 60 * i)
        rain[param].set_editor_property('collection', unreal.load_asset(WEATHER_MPC))
        rain[param].set_editor_property('parameter_name', param)
    rained = _expr(mat, unreal.MaterialExpressionMultiply, -450, -700)
    link(rain['Wetness'], '', rained, 'A')
    link(_param_scalar(mat, 'Wetness_LocalAmount', 1.0, 'Wetness', -600, -580, 0,
                       desc='Scales the global wetness. 0 opts this instance out entirely'), '', rained, 'B')
    wet_amount = _expr(mat, unreal.MaterialExpressionMax, -300, -700)
    link(_param_scalar(mat, 'Wetness_Amount', 0.0, 'Wetness', -600, -520), '', wet_amount, 'A')
    link(rained, '', wet_amount, 'B')
    link(wet_amount, '', wet, 'Amount')
    link(rain['PuddleAmount'], '', wet, 'PuddleAmount')
    wet_defaults = [('Darkening', 0.55), ('RoughnessTarget', 0.25),
                    ('NormalFlatten', 0.4), ('CavityBias', 0.0), ('CavityContrast', 2.0),
                    ('CavityAmount', 1.0), ('PuddleDepth', 0.15), ('PuddleRoughness', 0.05)]
    wy = -400
    for name, default in wet_defaults:
        link(_param_scalar(mat, 'Wetness_' + name, default, 'Wetness', -300, wy), '', wet, name)
        wy += 50

    surface = {'BaseColor': (wet, 'BaseColor'), 'Normal': (wet, 'Normal'),
               'Roughness': (wet, 'Roughness')}

    # --- trample ----------------------------------------------------------
    # Only trample dents the terrain on its own. A hook may still displace it either way.
    trample_wpo = None
    # Read here and applied after accumulation. A print through snow has to be a dent in the snow,
    # and a covering laid over it afterwards would flatten the dent straight back out.
    trample = None
    trample_mask = None
    if INCLUDE_TRAMPLE:
        ensure_trample_parameters()
        build_trample_assets()
        collection = unreal.load_asset(TRAMPLE_MPC)

        bounds = {}
        for i, param in enumerate((TRAMPLE_CENTRE_PARAM, TRAMPLE_EXTENT_PARAM)):
            node = _expr(mat, unreal.MaterialExpressionCollectionParameter, 0, -1000 + 60 * i)
            node.set_editor_property('collection', collection)
            node.set_editor_property('parameter_name', param)
            bounds[param] = _mask3(mat, node, '', 150, -1000 + 60 * i)

        trample = _fn_call(mat, FN_ROOT + '/MF_MobTrample', 300, -1000)
        trample_tex = _param_texture(mat, 'TrampleMask', unreal.load_asset(BASE_TEX_HRC),
                                     'Trample', 0, -1120, 0)
        link(trample_tex, '', trample, 'Mask')
        link(wpos, '', trample, 'WorldPos')
        link(bounds[TRAMPLE_CENTRE_PARAM], '', trample, 'Centre')
        link(bounds[TRAMPLE_EXTENT_PARAM], '', trample, 'Extent')
        link(_param_scalar(mat, 'Trample_Depth', 1.0, 'Trample', 0, -880, 1,
                           desc='Scales what the render target holds into how deep a print reads'),
             '', trample, 'Depth')

        trample_mask = _static_switch(mat, 'bTrample', 'Trample', trample, 'Mask',
                                      _constant(mat, 0.0, 300, -820), '', 450, -900)

        # --- world position offset ---------------------------------------
        # Opt in per instance. A vertex tap is cheap but it is paid on every landscape vertex, in
        # the base pass and in every shadow pass, so it is not something to leave on by default.
        camera = _expr(mat, unreal.MaterialExpressionCameraPositionWS, 0, -1240)
        camera_distance = _expr(mat, unreal.MaterialExpressionDistance, 150, -1240)
        link(camera, '', camera_distance, 'A')
        link(wpos, '', camera_distance, 'B')

        offset = _fn_call(mat, FN_ROOT + '/MF_MobTrampleOffset', 300, -1240)
        link(trample_tex, '', offset, 'Mask')
        link(wpos, '', offset, 'WorldPos')
        link(bounds[TRAMPLE_CENTRE_PARAM], '', offset, 'Centre')
        link(bounds[TRAMPLE_EXTENT_PARAM], '', offset, 'Extent')
        link(camera_distance, '', offset, 'CameraDistance')

        oy = -1240
        for name, default, desc in (
                ('WPODepth', 24.0, 'How far a full strength print sinks the ground, in world units'),
                ('WPOFadeStart', 1500.0, 'Where the trench starts flattening out'),
                ('WPOFadeLength', 1500.0, 'Over what distance it flattens completely')):
            param = _param_scalar(mat, 'Trample_' + name, default, 'Trample', 0, oy, 10, desc=desc)
            if name == 'WPODepth' and not _trample_strength_is_uniform():
                param = _trample_vertex_depth(mat, param, wnormal, rock_layer, -300, oy)
            link(param, '', offset, name.replace('WPO', '') if name != 'WPODepth' else 'Depth')
            oy += 50

        flat = _expr(mat, unreal.MaterialExpressionConstant3Vector, 300, -1080)
        flat.set_editor_property('constant', unreal.LinearColor(0.0, 0.0, 0.0, 0.0))
        wpo_switch = _static_switch(mat, 'bTrampleWPO', 'Trample', offset, '', flat, '',
                                    600, -1240, default=False)
        trample_wpo = (wpo_switch, '')

        # Bounds are grown by this much wherever the material is used, so it stays near the deepest
        # print rather than the largest number anyone might type.
        mat.set_editor_property('max_world_position_offset_displacement', 96.0)

    # --- accumulation -----------------------------------------------------
    accum = None
    if INCLUDE_ACCUMULATION:
        wnz = _expr(mat, unreal.MaterialExpressionComponentMask, 150, -700)
        wnz.set_editor_property('r', False)
        wnz.set_editor_property('g', False)
        wnz.set_editor_property('b', True)
        wnz.set_editor_property('a', False)
        link(wnormal, '', wnz, '')

        accum = _fn_call(mat, FN_ROOT + '/MF_MobTerrainAccumulation', 600, -400)
        for pin in ('BaseColor', 'Normal', 'Roughness'):
            link(surface[pin][0], surface[pin][1], accum, pin)
        for pin in ('Cavity', 'Height'):
            link(acc[pin][0], acc[pin][1], accum, pin)
        link(wnz, '', accum, 'WorldNormalZ')
        link(macro_tex, 'R', accum, 'MacroNoise')
        if trample_mask is not None:
            link(trample_mask, '', accum, 'Trample')

        # How much has fallen is weather, so it comes from the collection and every material
        # follows one number. The local amount is what lets a sheltered patch opt out.
        ensure_weather_parameters()
        fallen = _expr(mat, unreal.MaterialExpressionCollectionParameter, 300, -700)
        fallen.set_editor_property('collection', unreal.load_asset(WEATHER_MPC))
        fallen.set_editor_property('parameter_name', SNOW_PARAM)

        local = _param_scalar(mat, 'Accumulation_LocalAmount', 1.0, 'Accumulation', 300, -650, 0,
                              desc='Scales the global fall. 0 opts this instance out entirely')
        weather = _expr(mat, unreal.MaterialExpressionMultiply, 400, -700)
        link(fallen, '', weather, 'A')
        link(local, '', weather, 'B')

        # Painted snow lies there whatever the weather is doing, and more can still fall on it.
        snow_paint = _expr(mat, unreal.MaterialExpressionLandscapeLayerSample, 300, -760)
        snow_paint.set_editor_property('parameter_name', 'Snow')
        snow_paint.set_editor_property('preview_weight', 0.0)
        amount = _expr(mat, unreal.MaterialExpressionMax, 500, -700)
        link(weather, '', amount, 'A')
        link(snow_paint, '', amount, 'B')
        link(amount, '', accum, 'Amount')

        ay = -400
        for name, default in (('Facing', 0.6), ('CavityBias', 0.4),
                              ('NoiseAmount', 0.5), ('CoverRoughness', 0.85), ('TrampleErase', 1.0)):
            link(_param_scalar(mat, 'Accumulation_' + name, default, 'Accumulation', 300, ay),
                 '', accum, name)
            ay += 50
        link(_param_vector(mat, 'Accumulation_Colour', (0.86, 0.90, 0.96), 'Accumulation', 300, ay),
             '', accum, 'Colour')

        surface = {p: (accum, p) for p in ('BaseColor', 'Normal', 'Roughness')}

    if INCLUDE_TRAMPLE:
        applied = _fn_call(mat, FN_ROOT + '/MF_MobTrampleApply', 800, -400)
        for pin in ('BaseColor', 'Normal', 'Roughness'):
            link(surface[pin][0], surface[pin][1], applied, pin)
        for pin in ('Cavity', 'Height'):
            link(acc[pin][0], acc[pin][1], applied, pin)
        look = {}
        ty = -400
        for name, default in (('Darkening', 0.7), ('RoughnessTarget', 0.35), ('NormalStrength', 1.0)):
            look[name] = _param_scalar(mat, 'Trample_' + name, default, 'Trample', 600, ty, 2)
            ty += 50
        link(look['NormalStrength'], '', applied, 'NormalStrength')

        if _trample_is_uniform():
            link(trample, 'Mask', applied, 'Mask')
            link(trample, 'Gradient', applied, 'Gradient')
            link(look['Darkening'], '', applied, 'Darkening')
            link(look['RoughnessTarget'], '', applied, 'RoughnessTarget')
        else:
            weight_pins = _layer_weight_pins(base_weight, blocks)
            response = custom(mat, _trample_response_code(rock_layer), CMOT.CMOT_FLOAT1,
                              [p[0] for p in weight_pins]
                              + ['SlopeMask', 'Cover', 'Mask', 'Gradient', 'Darkening', 'RoughnessTarget'],
                              [('OutGradient', CMOT.CMOT_FLOAT2), ('OutDarkening', CMOT.CMOT_FLOAT1),
                               ('OutRoughnessTarget', CMOT.CMOT_FLOAT1)],
                              650, -200, 'Trample per layer')
            for pin, src, out in weight_pins:
                link(src, out, response, pin)
            link(slope_mask[0], slope_mask[1], response, 'SlopeMask')
            if accum is not None:
                link(accum, 'Mask', response, 'Cover')
            else:
                link(_constant(mat, 0.0, 500, -150), '', response, 'Cover')
            link(trample, 'Mask', response, 'Mask')
            link(trample, 'Gradient', response, 'Gradient')
            link(look['Darkening'], '', response, 'Darkening')
            link(look['RoughnessTarget'], '', response, 'RoughnessTarget')

            link(response, '', applied, 'Mask')
            link(response, 'OutGradient', applied, 'Gradient')
            link(response, 'OutDarkening', applied, 'Darkening')
            link(response, 'OutRoughnessTarget', applied, 'RoughnessTarget')

        # Switched here rather than around the sample, so an instance with trample off compiles
        # none of the three taps: a static switch takes its dead branch with it.
        surface = {p: (_static_switch(mat, 'bTrample', 'Trample', applied, p,
                                      surface[p][0], surface[p][1], 950, -400 + 100 * i), '')
                   for i, p in enumerate(('BaseColor', 'Normal', 'Roughness'))}

    # --- weather hooks ----------------------------------------------------
    sig.update(surface)
    sig['Cavity'] = acc['Cavity']
    sig['Height'] = acc['Height']
    sig = mob_hooks.apply(mat, mob_hooks.WEATHER, sig, 1000, -1800)
    surface = {pin: sig[pin] for pin in ('BaseColor', 'Normal', 'Roughness')}

    # --- global grade -----------------------------------------------------
    specular = _param_scalar(mat, 'Specular', 0.35, 'Global', 100, -500)

    grade = custom(mat, _CODE_GLOBAL_GRADE, CMOT.CMOT_FLOAT3,
                   ['BaseColor', 'Normal', 'Roughness', 'Cavity', 'Specular', 'DistanceFade',
                    'GlobalHue', 'GlobalSaturation', 'GlobalValue', 'GlobalTint',
                    'GlobalNormalFlatten', 'GlobalRoughnessMin',
                    'CavityColorAmount', 'CavitySpecularAmount',
                    'DistanceDesaturation', 'DistanceColor', 'DistanceColorAmount'],
                   [('OutNormal', CMOT.CMOT_FLOAT3), ('OutRoughness', CMOT.CMOT_FLOAT1),
                    ('OutSpecular', CMOT.CMOT_FLOAT1)],
                   400, -400, 'Global grade')
    for pin in ('BaseColor', 'Normal', 'Roughness'):
        link(surface[pin][0], surface[pin][1], grade, pin)
    grade_cavity = sig['Cavity']
    if BUILD_PROJECT_OUTPUTS:
        # The cached ground was darkened by its cavity as it was written
        grade_cavity = (_static_switch(mat, 'bUseRVT', 'Global', _constant(mat, 1.0, 100, -650), '',
                                       sig['Cavity'][0], sig['Cavity'][1], 250, -650), '')
    link(grade_cavity[0], grade_cavity[1], grade, 'Cavity')
    link(specular, '', grade, 'Specular')
    link(fade, '', grade, 'DistanceFade')
    gy = -400
    for name, default in (('GlobalHue', 0.0), ('GlobalSaturation', 1.0), ('GlobalValue', 1.0),
                          ('GlobalNormalFlatten', 0.0), ('GlobalRoughnessMin', 0.0),
                          ('CavityColorAmount', 0.5), ('CavitySpecularAmount', 0.5),
                          ('DistanceDesaturation', 0.0), ('DistanceColorAmount', 0.0)):
        link(_param_scalar(mat, name, default, 'Global', 100, gy), '', grade, name)
        gy += 50
    link(_param_vector(mat, 'GlobalTint', (1.0, 1.0, 1.0), 'Global', 100, gy), '', grade, 'GlobalTint')
    link(_param_vector(mat, 'DistanceColor', (0.55, 0.62, 0.72), 'Global', 100, gy + 50),
         '', grade, 'DistanceColor')

    # --- shading hooks ----------------------------------------------------
    sig['BaseColor'] = (grade, '')
    sig['Normal'] = (grade, 'OutNormal')
    sig['Roughness'] = (grade, 'OutRoughness')
    sig['Specular'] = (grade, 'OutSpecular')
    sig = mob_hooks.apply(mat, mob_hooks.SHADING, sig, 1400, -1800)
    sig = _seed_optional_outputs(mat, sig)

    # --- world position offset hooks --------------------------------------
    # Added rather than replacing, so a project's own displacement stacks with the trample dent.
    hooked = mob_hooks.apply(mat, mob_hooks.WPO, sig, 1400, -2400).get('WorldPositionOffset')
    if hooked is not None and trample_wpo is not None:
        total = _expr(mat, unreal.MaterialExpressionAdd, 1600, -2400)
        link(trample_wpo[0], trample_wpo[1], total, 'A')
        link(hooked[0], hooked[1], total, 'B')
        hooked = (total, '')
    offset_out = hooked or trample_wpo
    if offset_out is not None:
        MEL.connect_material_property(offset_out[0], offset_out[1],
                                      unreal.MaterialProperty.MP_WORLD_POSITION_OFFSET)

    # --- runtime virtual texture -----------------------------------------
    # Only wired when the project asks for it. The RVT, the physical materials and the grass types
    # are all game assets, so referencing them unconditionally would leave the shipped material
    # pointing at packages that do not exist outside the project it was authored in.
    MP = unreal.MaterialProperty
    if not BUILD_PROJECT_OUTPUTS:
        _connect_landscape_outputs(mat, mob_hooks.apply(mat, mob_hooks.OUTPUT, sig, 1800, -1800))

        _spread(MEL.get_material_expressions(mat))
        errors = MEL.recompile_material(mat)
        save(mat)
        for e in errors:
            _log('COMPILE ERROR: ' + str(e))
        _log('built M_%s, %d node(s), %d error(s)'
             % (MASTER_NAME, MEL.get_num_material_expressions(mat), len(errors)))
        return mat, errors

    # Pages are drawn once and kept, so they hold the ground alone: weather and footprints go on after it is read back.
    rvt_out = _expr(mat, unreal.MaterialExpressionRuntimeVirtualTextureOutput, 1400, 200)
    for pin in ('Normal', 'Roughness'):
        link(ground[pin][0], ground[pin][1], rvt_out, pin)
    shaded = custom(mat, 'return MobApplyCavity(BaseColor, Cavity, Amount);', CMOT.CMOT_FLOAT3,
                    ['BaseColor', 'Cavity', 'Amount'], [], 1100, 200, 'Cavity into the cached ground')
    link(ground['BaseColor'][0], ground['BaseColor'][1], shaded, 'BaseColor')
    link(ground['Cavity'][0], ground['Cavity'][1], shaded, 'Cavity')
    link(_param_scalar(mat, 'CavityColorAmount', 0.5, 'Global', 950, 300), '', shaded, 'Amount')
    written = _static_switch(mat, 'bUseRVT', 'Global', shaded, '', ground['BaseColor'][0], ground['BaseColor'][1],
                             1250, 100)
    link(written, '', rvt_out, 'BaseColor')
    link(worldz, '', rvt_out, 'WorldHeight')

    if INCLUDE_DEBUG:
        colour, normal = _landscape_debug(
            mat, blocks, acc, sig['BaseColor'], sig['Normal'], wet,
            (trample_mask, '') if trample_mask is not None else None,
            (accum, 'Mask') if accum is not None else None)
        sig['BaseColor'], sig['Normal'] = (colour, ''), (normal, '')

    _connect_landscape_outputs(mat, mob_hooks.apply(mat, mob_hooks.OUTPUT, sig, 1800, -1800))

    # --- physical material output ----------------------------------------
    build_physical_materials()

    # The base layer takes the weight the painted layers left it, not its own painted weight,
    # which is zero everywhere nobody has painted. Zero there loses to anything at all, and slope
    # rock's noise is never quite zero, so untouched ground reported as rock.
    phys_pins = _layer_weight_pins(base_weight, blocks)
    phys_pins += [('SlopeMask', slope, 'Mask'), ('MossMask', moss, 'Mask'), ('WetMask', wet, 'Mask')]
    if accum is not None:
        phys_pins += [('SnowMask', accum, 'Mask')]

    phys_code, phys_map = _physmat_code()
    phys = custom(mat, phys_code, CMOT.CMOT_FLOAT1, [p[0] for p in phys_pins],
                  [(out, CMOT.CMOT_FLOAT1) for _pm, out in phys_map if out],
                  700, 600, 'Footstep surfaces')
    for pin, src, out in phys_pins:
        link(src, out, phys, pin)

    phys_out = _expr(mat, unreal.MaterialExpressionLandscapePhysicalMaterialOutput, 1200, 600)
    entries = []
    for pm_name, _out in phys_map:
        entry = unreal.PhysicalMaterialInput()
        entry.set_editor_property('physical_material', unreal.load_asset(PHYSMAT_DIR + '/' + pm_name))
        entries.append(entry)
    phys_out.set_editor_property('inputs', entries)
    # Input pins are named after the physical material asset, so this has to run after the array
    # is assigned.
    for pm_name, out in phys_map:
        link(phys, out, phys_out, pm_name)

    # --- grass output -----------------------------------------------------
    grass_types = build_grass_types()
    if grass_types:
        grass_out = _expr(mat, unreal.MaterialExpressionLandscapeGrassOutput, 1200, 1000)
        grass_entries = []
        for layer in grass_types:
            entry = unreal.GrassInput()
            entry.set_editor_property('name', layer)
            entry.set_editor_property('grass_type', grass_types[layer])
            grass_entries.append(entry)
        grass_out.set_editor_property('grass_types', grass_entries)
        # Pin names come from the Name field, so the array has to be set first.
        for layer in grass_types:
            link(blocks[layer][1], 'Weight', grass_out, layer)

    _spread(MEL.get_material_expressions(mat))
    errors = MEL.recompile_material(mat)
    save(mat)
    for e in errors:
        _log('COMPILE ERROR: ' + str(e))
    _log('built M_%s, %d node(s), %d error(s)'
         % (MASTER_NAME, MEL.get_num_material_expressions(mat), len(errors)))
    return mat, errors


def _trample_vertex_depth(mat, depth_param, wnormal, rock_layer, x, y):
    """Trample_WPODepth scaled by how readily the painted ground under the vertex takes a print."""
    sampled = _trample_vertex_layers()
    node = custom(mat, _trample_vertex_code(rock_layer, sampled), CMOT.CMOT_FLOAT1,
                  [l + 'W' for l in sampled] + ['Normal', 'SlopeStart', 'SlopeEnd', 'Depth'], [],
                  x, y, 'Trample sink per layer')
    for i, layer in enumerate(sampled):
        sample = _expr(mat, unreal.MaterialExpressionLandscapeLayerSample, x - 300, y + 60 * i)
        sample.set_editor_property('parameter_name', layer)
        sample.set_editor_property('preview_weight', 0.0)
        link(sample, '', node, layer + 'W')
    link(wnormal, '', node, 'Normal')
    link(_param_scalar(mat, 'SlopeRock_SlopeStart', 32.0, 'Slope Rock', x - 300, y - 100), '', node, 'SlopeStart')
    link(_param_scalar(mat, 'SlopeRock_SlopeEnd', 55.0, 'Slope Rock', x - 300, y - 50), '', node, 'SlopeEnd')
    link(depth_param, '', node, 'Depth')
    return node


def _layer_weight_pins(base_weight, blocks):
    """(pin, node, output) per layer, named <Layer>W, for a Custom node summing over layers.

    The base layer takes the weight the painted layers left it, not its own painted weight, which
    is zero everywhere nobody has painted.
    """
    return [(layer + 'W',
             base_weight if index == 0 else blocks[layer][1],
             '' if index == 0 else 'Weight')
            for index, (layer, _s, _p) in enumerate(LAYERS)]


def _find_param(mat, name):
    for e in MEL.get_material_expressions(mat):
        if isinstance(e, unreal.MaterialExpressionScalarParameter):
            if str(e.get_editor_property('parameter_name')) == name:
                return e
    raise KeyError(name)


# ---------------------------------------------------------------------------
# PROJECT INTEGRATION: physical materials and layer infos
# ---------------------------------------------------------------------------
#
# Footstep surfaces and paint layer infos belong to the game. Set these to the project's own
# folders before running the phases below.

PHYSMAT_DIR = '/Game/VFX/Footsteps'
LAYERINFO_DIR = '/Game/Environment/Landscape/LayerInfo'

# Created if absent. Surface types come from DefaultEngine.ini's PhysicalSurfaces, so these names
# have to match what the project registered there.
NEW_PHYSMATS = [
    ('PhysMat_Stone', 'SURFACE_TYPE8'),
    ('PhysMat_ForestFloor', 'SURFACE_TYPE3'),
    ('PhysMat_Mud', 'SURFACE_TYPE9'),
    ('PhysMat_Snow', 'SURFACE_TYPE10'),
]

# Overlay layers paint on top of the weight-blended set, so they must not take weight from it.
OVERLAY_LAYERS = ['Moss', 'Wetness', 'Snow']


def build_physical_materials():
    created = []
    for name, surface in NEW_PHYSMATS:
        path = PHYSMAT_DIR + '/' + name
        if EAL.does_asset_exist(path):
            pm = unreal.load_asset(path)
        else:
            pm = _tools().create_asset(name, PHYSMAT_DIR, unreal.PhysicalMaterial,
                                       unreal.PhysicalMaterialFactoryNew())
        pm.set_editor_property('surface_type', getattr(unreal.PhysicalSurface, surface))
        save(pm)
        created.append(pm)
    _log('physical materials ready')
    return created


def configure_layer_infos():
    """Configures the LandscapeLayerInfoObject assets the landscape editor created.

    The assets themselves cannot be authored here: ULandscapeLayerInfoObject::LayerName is
    VisibleAnywhere, so Python refuses to set it, and the only function that does
    (UE::Landscape::CreateTargetLayerInfo) is not exposed. Create them once from Landscape mode
    with the + next to each target layer, then run this to set blend method and physical
    material. Reports any layer it could not find.
    """
    BM = unreal.LandscapeTargetLayerBlendMethod
    found, missing = {}, []
    wanted = ([(layer, physmat, BM.FINAL_WEIGHT_BLENDING) for layer, _s, physmat in LAYERS]
              + [(layer, None, BM.NONE) for layer in OVERLAY_LAYERS])

    existing = _layer_info_assets()
    for layer, physmat_name, blend in wanted:
        info = existing.get(layer)
        if info is None:
            missing.append(layer)
            continue
        info.set_editor_property('blend_method', blend)
        if physmat_name:
            pm_path = PHYSMAT_DIR + '/' + physmat_name
            if EAL.does_asset_exist(pm_path):
                info.set_editor_property('phys_material', unreal.load_asset(pm_path))
        # Left dirty on purpose: saving a source-controlled asset raises a modal checkout prompt
        # that blocks the game thread, and this runs over a remote python channel.
        found[layer] = info

    _log('configured %d layer info(s)' % len(found))
    if missing:
        _log('MISSING layer infos, create them from Landscape mode: ' + ', '.join(missing))
    return found, missing


def _layer_info_assets():
    """Every layer info in the project, keyed by the layer name recorded on the asset."""
    registry = unreal.AssetRegistryHelpers.get_asset_registry()
    f = unreal.ARFilter(
        class_paths=[unreal.TopLevelAssetPath('/Script/Landscape', 'LandscapeLayerInfoObject')],
        recursive_classes=True)
    out = {}
    for asset in registry.get_assets(f):
        info = unreal.load_asset(str(asset.package_name))
        out[str(info.get_editor_property('layer_name'))] = info
    return out


# How the paint layers and procedural masks resolve to a footstep surface. Weights are summed per
# physical material and the engine takes the dominant one.
#
# Bucket variable, the physical material it becomes, and the output pin carrying it. Grass is the
# node's return value, so its pin is empty. Grass, Soil and Stone are always present: moss feeds
# grass, wet soil feeds mud, and slope rock feeds stone whether or not anything is painted them.
_PHYSMAT_BUCKETS = [
    ('Grass',  'PhysMat_Grass',       '',          True),
    ('Soil',   'PhysMat_Ground',      'OutSoil',   True),
    ('Stone',  'PhysMat_Stone',       'OutStone',  True),
    ('Gravel', 'PhysMat_Gravel',      'OutGravel', False),
    ('Forest', 'PhysMat_ForestFloor', 'OutForest', False),
    ('Sand',   'PhysMat_Sand',        'OutSand',   False),
]

# Mud is what soil becomes when it is wet, so it is derived rather than summed from a paint layer.
_PHYSMAT_MUD = ('Mud', 'PhysMat_Mud', 'OutMud')

# Snow covers whatever it lies on, so it takes its share from every other surface.
_PHYSMAT_SNOW = ('Snow', 'PhysMat_Snow', 'OutSnow')


def _physmat_code():
    """The footstep surface body, summed from the layers this recipe actually paints.

    Generated rather than fixed: the layer set is per recipe, so naming a weight the recipe has no
    layer for would not compile, and a bucket nothing paints would claim a physical material that
    can never win. Which bucket a layer lands in is the physical material named on it.
    """
    sums = {}
    for layer, _surface, physmat in LAYERS:
        sums.setdefault(physmat, []).append(layer + 'W')

    used = [b for b in _PHYSMAT_BUCKETS if b[3] or sums.get(b[1])]

    lines = []
    for var, physmat, _out, _always in used:
        terms = sums.get(physmat)
        lines.append('float %s = %s;' % (var, ' + '.join(terms) if terms else '0.0f'))

    lines += [
        '',
        '// Slope rock and moss are never painted, so without this they would inherit whatever',
        '// layer happens to be underneath and a cliff face would sound like grass.',
        'Stone = max(Stone, SlopeMask);',
        'Grass = max(Grass, MossMask);',
        '',
        '// Wet soil is mud, which is why mud needs no paint layer of its own.',
        'float %s = Soil * WetMask;' % _PHYSMAT_MUD[0],
        'Soil = Soil * (1.0f - WetMask);',
    ]

    # A layer can still name the mud material, for ground that is meant to stay churned whatever
    # the weather is doing. Folded in rather than replacing, so wet soil nearby still reads as mud.
    painted_mud = sums.get(_PHYSMAT_MUD[1])
    if painted_mud:
        lines.append('%s = max(%s, %s);' % (_PHYSMAT_MUD[0], _PHYSMAT_MUD[0],
                                            ' + '.join(painted_mud)))
    if INCLUDE_ACCUMULATION:
        lines.append('float Bare = 1.0f - SnowMask;')
        for var in [b[0] for b in used] + [_PHYSMAT_MUD[0]]:
            lines.append('%s *= Bare;' % var)
        lines.append('%s = saturate(SnowMask);' % _PHYSMAT_SNOW[2])
    lines.append('')

    out_map = [(physmat, out) for _var, physmat, out, _always in used]
    out_map.append((_PHYSMAT_MUD[1], _PHYSMAT_MUD[2]))
    if INCLUDE_ACCUMULATION:
        out_map.append((_PHYSMAT_SNOW[1], _PHYSMAT_SNOW[2]))

    # The bucket with no output pin is the one the node returns.
    returned = [var for var, _physmat, out, _always in used if not out]
    for var, _physmat, out, _always in used:
        if out:
            lines.append('%s = saturate(%s);' % (out, var))
    lines.append('%s = saturate(%s);' % (_PHYSMAT_MUD[2], _PHYSMAT_MUD[0]))
    lines.append('return saturate(%s);' % returned[0])

    return '\n'.join(lines) + '\n', out_map


# ---------------------------------------------------------------------------
# PROJECT INTEGRATION: landscape grass
# ---------------------------------------------------------------------------
#
# Grass types name meshes and materials the game owns, so this table is meant to be edited.

GRASS_DIR = '/Game/Environment/Foliage'

# The project ships FoliageType assets for these meshes but no LandscapeGrassType, which is what
# the grass output needs. Same meshes, driven by paint weight instead of hand placement.
GRASS_TYPES = [
    ('LGT_MobGrass', 'Grass', [
        ('/Game/Environment/Meshes/ST_Grass_Short', '/Game/Environment/Materials/MI_Grass_Short', 400.0),
        ('/Game/Environment/Meshes/ST_Grass_Mid', '/Game/Environment/Materials/MI_Grass_Mid', 250.0),
        ('/Game/Environment/Meshes/ST_Grass_Tall', '/Game/Environment/Materials/MI_Grass_Tall', 120.0),
    ]),
    ('LGT_MobDryGrass', 'DryGrass', [
        ('/Game/Environment/Meshes/ST_Grass_Short', '/Game/Environment/Materials/MI_Grass_Short', 260.0),
        ('/Game/Environment/Meshes/ST_Grass_Mid', '/Game/Environment/Materials/MI_Grass_Mid', 140.0),
    ]),
    ('LGT_MobUndergrowth', 'ForestFloor', [
        ('/Game/Environment/Meshes/ST_Grass_Short', '/Game/Environment/Materials/MI_Grass_Short', 320.0),
    ]),
]


def build_grass_types():
    # A grass type names a paint layer, and the grass output takes that layer's weight as a pin.
    # A recipe that does not paint the layer has no weight to give it, so the whole entry is
    # skipped rather than authored and left dangling.
    painted = {layer for layer, _s, _p in LAYERS}

    built = {}
    for asset_name, layer, varieties in GRASS_TYPES:
        if layer not in painted:
            _log('no %s layer here, skipping %s' % (layer, asset_name))
            continue
        path = GRASS_DIR + '/' + asset_name
        if EAL.does_asset_exist(path):
            gt = unreal.load_asset(path)
        else:
            gt = _tools().create_asset(asset_name, GRASS_DIR, unreal.LandscapeGrassType,
                                       unreal.LandscapeGrassTypeFactory())
        entries = []
        for mesh_path, material_path, density in varieties:
            if not EAL.does_asset_exist(mesh_path):
                _log('missing grass mesh, skipped: ' + mesh_path)
                continue
            v = unreal.GrassVariety()
            v.set_editor_property('grass_mesh', unreal.load_asset(mesh_path))
            if EAL.does_asset_exist(material_path):
                v.set_editor_property('override_materials', [unreal.load_asset(material_path)])
            v.set_editor_property('grass_density', unreal.PerPlatformFloat(density))
            v.set_editor_property('start_cull_distance', unreal.PerPlatformInt(2000))
            v.set_editor_property('end_cull_distance', unreal.PerPlatformInt(4000))
            v.set_editor_property('random_rotation', True)
            v.set_editor_property('align_to_surface', True)
            v.set_editor_property('cast_dynamic_shadow', False)
            entries.append(v)
        gt.set_editor_property('grass_varieties', entries)
        save(gt)
        built[layer] = gt
    _log('built %d landscape grass type(s)' % len(built))
    return built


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


def build_material_instances():
    """The instance a landscape uses, plus a variant for targets without virtual texturing.

    Where r.VirtualTextures is off the RVT sample returns nothing, so bUseRVT off routes the base
    pass through the layer blend directly instead. Trim the layer set on that variant per map: the
    static switches compile unused layers out entirely. bUseRVT only exists when
    BUILD_PROJECT_OUTPUTS is on.

    The variant is a child of the instance rather than of the master, so it differs by the switches
    alone and everything authored on the instance reaches it.
    """
    master = unreal.load_asset(ROOT + '/M_' + MASTER_NAME)

    base = _get_or_create_instance('MI_' + MASTER_NAME, master)
    if BUILD_PROJECT_OUTPUTS:
        MEL.set_material_instance_static_switch_parameter_value(base, 'bUseRVT', True)
    if INCLUDE_TRAMPLE:
        trample_rt = unreal.load_asset(ROOT + '/Trample/RT_' + MASTER_NAME + 'Trample')
        if trample_rt:
            # The volume draws into this target; without the same asset on the instance the
            # material reads the placeholder underneath and no print can ever appear.
            MEL.set_material_instance_texture_parameter_value(base, 'TrampleMask', trample_rt)
        else:
            _log('MISSING trample render target for MI_' + MASTER_NAME)
    save(base)

    switch = _get_or_create_instance('MI_' + MASTER_NAME + '_Switch', base)
    if BUILD_PROJECT_OUTPUTS:
        MEL.set_material_instance_static_switch_parameter_value(switch, 'bUseRVT', False)
    for layer, _s, _p in LAYERS:
        MEL.set_material_instance_static_switch_parameter_value(switch, layer + '_HexTiling', False)
        MEL.set_material_instance_static_switch_parameter_value(switch, layer + '_DualScale', False)
    save(switch)

    if BUILD_PROJECT_OUTPUTS:
        # For platforms the project lists in Mob Landscape's settings. A child of the lighter variant, since its
        # layers are still drawn whenever a page is.
        cached = _get_or_create_instance('MI_' + MASTER_NAME + '_Cached', switch)
        MEL.set_material_instance_static_switch_parameter_value(cached, 'bUseRVT', True)
        save(cached)

    _log('built material instances')
    return base, switch


# ---------------------------------------------------------------------------
# Level wiring
# ---------------------------------------------------------------------------

def wire_rvt(recipe=None, expand=0.0):
    """wire_landscape_rvt, against the RVT assets a recipe names.

    The entry point the Mat menu runs: which RVTs the landscape writes into is the recipe's, so
    the module has to be describing that recipe before the level is touched.
    """
    import mob_recipe
    import importlib as _il
    _il.reload(mob_recipe)
    _il.reload(mob_version)
    mob_recipe.apply_landscape(sys.modules[__name__], mob_recipe.load(recipe))

    if not BUILD_PROJECT_OUTPUTS:
        raise RuntimeError('this recipe has Build Project Outputs off, so its master has no RVT to wire')

    build_rvt_assets()
    return wire_landscape_rvt(expand)


def wire_landscape_rvt(expand=0.0):
    """Points the open level's landscape at both RVTs and fits a volume to each.

    RuntimeVirtualTextureComponent exposes only VirtualTexture to Python - BoundsAlignActor and
    the Set Bounds button are editor-only C++ - so the volume transform is built the same way
    RuntimeVirtualTexture::SetBounds does it: the component's local box is the unit cube, so
    location is the bounds minimum and scale is the bounds size.
    """
    editor = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem)
    actors = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
    world = editor.get_editor_world()

    landscapes = unreal.GameplayStatics.get_all_actors_of_class(world, unreal.Landscape)
    if not landscapes:
        raise RuntimeError('no Landscape actor in %s' % world.get_name())
    landscape = landscapes[0]

    terrain = unreal.load_asset(RVT_TERRAIN)
    height = unreal.load_asset(RVT_HEIGHT)
    rvts = [terrain, height]

    proxies = unreal.GameplayStatics.get_all_actors_of_class(world, unreal.LandscapeStreamingProxy)
    for proxy in [landscape] + list(proxies):
        proxy.set_editor_property('runtime_virtual_textures', rvts)
        proxy.set_editor_property('virtual_texture_render_pass_type',
                                  unreal.RuntimeVirtualTextureMainPassType.EXCLUSIVE
                                  if False else unreal.RuntimeVirtualTextureMainPassType.ALWAYS)
        # One quad a section instead of its full mesh, for every tile. Only right where the two line up.
        proxy.set_editor_property('virtual_texture_render_with_quad',
                                  abs(proxy.get_actor_rotation().yaw) < 0.01)

    # Union the landscape and every proxy, since a World Partition landscape carries its
    # geometry on the proxies rather than the parent actor.
    box_min = None
    box_max = None
    for actor in [landscape] + list(proxies):
        origin, extent = actor.get_actor_bounds(False)
        lo = unreal.Vector(origin.x - extent.x, origin.y - extent.y, origin.z - extent.z)
        hi = unreal.Vector(origin.x + extent.x, origin.y + extent.y, origin.z + extent.z)
        if box_min is None:
            box_min, box_max = lo, hi
        else:
            box_min = unreal.Vector(min(box_min.x, lo.x), min(box_min.y, lo.y), min(box_min.z, lo.z))
            box_max = unreal.Vector(max(box_max.x, hi.x), max(box_max.y, hi.y), max(box_max.z, hi.z))

    if expand > 0.0:
        box_min = unreal.Vector(box_min.x - expand, box_min.y - expand, box_min.z - expand)
        box_max = unreal.Vector(box_max.x + expand, box_max.y + expand, box_max.z + expand)

    size = unreal.Vector(max(box_max.x - box_min.x, 1.0),
                         max(box_max.y - box_min.y, 1.0),
                         max(box_max.z - box_min.z, 1.0))

    existing = {}
    for vol in unreal.GameplayStatics.get_all_actors_of_class(world, unreal.RuntimeVirtualTextureVolume):
        comp = vol.get_editor_property('virtual_texture_component')
        existing[comp.get_editor_property('virtual_texture')] = vol

    made = []
    for rvt in rvts:
        vol = existing.get(rvt)
        if vol is None:
            vol = actors.spawn_actor_from_class(unreal.RuntimeVirtualTextureVolume,
                                                box_min, unreal.Rotator(0.0, 0.0, 0.0))
            vol.get_editor_property('virtual_texture_component').set_editor_property('virtual_texture', rvt)
        vol.set_actor_label('RVTVolume_' + rvt.get_name())
        vol.set_actor_location(box_min, False, False)
        vol.set_actor_scale3d(size)
        made.append(vol)

    _log('RVT wired: bounds min %s size %s' % (box_min, size))
    return landscape, made


# ---------------------------------------------------------------------------
# Mesh blending
# ---------------------------------------------------------------------------

_CODE_RVT_BLEND = """
// Height above the terrain surface, so a mesh sunk into the ground reads 1 at its base and
// falls off to 0 once it clears BlendDistance.
float Above = WorldZ - TerrainHeight - BlendOffset;
float A = 1.0f - smoothstep(0.0f, max(BlendDistance, MOB_EPS), Above);
A = pow(saturate(A), max(BlendSharpness, MOB_EPS)) * saturate(Amount);
return A;
"""


def build_rvt_blend_function():
    """MF_MobRVTBlend: fades a mesh's surface into the terrain it is standing in.

    Reads the same two runtime virtual textures the landscape writes, so the rock meeting the
    ground shows the ground's own blended layers rather than a hard silhouette. Costs the mesh
    two virtual texture samples, so it sits behind a static switch on the mesh material.
    """
    fn = get_or_create_function(
        'MF_MobRVTBlend',
        'Blends a mesh into the landscape near its base using the terrain runtime virtual '
        'textures. Enable per material instance; it does nothing where r.VirtualTextures is off.')

    base = _attr_inputs(fn, '', -1200, 0)
    amount = fn_input(fn, 'Amount', FIT.FUNCTION_INPUT_SCALAR, -1200, 300, 20, default=1.0)
    distance = fn_input(fn, 'BlendDistance', FIT.FUNCTION_INPUT_SCALAR, -1200, 360, 21, default=60.0,
                        description='World units above the terrain over which the mesh takes over')
    offset = fn_input(fn, 'BlendOffset', FIT.FUNCTION_INPUT_SCALAR, -1200, 420, 22, default=0.0)
    sharpness = fn_input(fn, 'BlendSharpness', FIT.FUNCTION_INPUT_SCALAR, -1200, 480, 23, default=1.0)

    terrain = _fnexpr(
        fn, unreal.MaterialExpressionRuntimeVirtualTextureSample, -800, -300)
    terrain.set_editor_property('virtual_texture', unreal.load_asset(RVT_TERRAIN))
    terrain.set_editor_property('material_type',
                                unreal.RuntimeVirtualTextureMaterialType.BASE_COLOR_NORMAL_ROUGHNESS)

    height = _fnexpr(
        fn, unreal.MaterialExpressionRuntimeVirtualTextureSample, -800, 0)
    height.set_editor_property('virtual_texture', unreal.load_asset(RVT_HEIGHT))
    height.set_editor_property('material_type', unreal.RuntimeVirtualTextureMaterialType.WORLD_HEIGHT)

    wpos = _fnexpr(fn, unreal.MaterialExpressionWorldPosition, -1200, 560)
    worldz = _fnexpr(fn, unreal.MaterialExpressionComponentMask, -1000, 560)
    worldz.set_editor_property('r', False)
    worldz.set_editor_property('g', False)
    worldz.set_editor_property('b', True)
    worldz.set_editor_property('a', False)
    link(wpos, '', worldz, '')

    alpha = custom(fn, _CODE_RVT_BLEND, CMOT.CMOT_FLOAT1,
                   ['WorldZ', 'TerrainHeight', 'BlendDistance', 'BlendOffset', 'BlendSharpness', 'Amount'],
                   [], -500, 300, 'Terrain blend alpha')
    link(worldz, '', alpha, 'WorldZ')
    link(height, 'WorldHeight', alpha, 'TerrainHeight')
    link(distance, '', alpha, 'BlendDistance')
    link(offset, '', alpha, 'BlendOffset')
    link(sharpness, '', alpha, 'BlendSharpness')
    link(amount, '', alpha, 'Amount')

    # The terrain side of the lerp comes from the virtual texture rather than a second attribute
    # set, so it always matches whatever the landscape actually renders.
    pairs = (('BaseColor', 'BaseColor'), ('Normal', 'Normal'), ('Roughness', 'Roughness'))
    y = -300
    for attr, rvt_output in pairs:
        mix = _fnexpr(
            fn, unreal.MaterialExpressionLinearInterpolate, -200, y)
        link(base[attr], '', mix, 'A')
        link(terrain, rvt_output, mix, 'B')
        link(alpha, '', mix, 'Alpha')
        src = mix
        if attr == 'Normal':
            src = _fnexpr(fn, unreal.MaterialExpressionNormalize, 0, y)
            link(mix, '', src, '')
        link(src, '', fn_output(fn, attr, 300, y, len(pairs)), '')
        y += 150

    link(base['Cavity'], '', fn_output(fn, 'Cavity', 300, y, 3), '')
    link(alpha, '', fn_output(fn, 'Alpha', 300, y + 150, 4), '')

    _finish_fn(fn)
    save(fn)
    _log('built MF_MobRVTBlend')
    return fn


# ---------------------------------------------------------------------------
# Paint test
# ---------------------------------------------------------------------------

def _paint_blob_material():
    """A radial gradient in UI domain, the only domain DrawMaterialToRenderTarget accepts."""
    mat = get_or_create_material(ROOT + '/Tests', 'M_MobPaintBlob')
    mat.set_editor_property('material_domain', unreal.MaterialDomain.MD_UI)

    uv = _expr(mat, unreal.MaterialExpressionTextureCoordinate, -600, 0)
    node = custom(mat, 'return 1.0f - smoothstep(Inner, Outer, length(UV - 0.5f));',
                  CMOT.CMOT_FLOAT1, ['UV', 'Inner', 'Outer'], [], -300, 0, 'radial blob')
    link(uv, '', node, 'UV')
    inner = _expr(mat, unreal.MaterialExpressionConstant, -600, 100)
    inner.set_editor_property('r', 0.12)
    outer = _expr(mat, unreal.MaterialExpressionConstant, -600, 160)
    outer.set_editor_property('r', 0.30)
    link(inner, '', node, 'Inner')
    link(outer, '', node, 'Outer')
    MEL.connect_material_property(node, '', unreal.MaterialProperty.MP_EMISSIVE_COLOR)
    MEL.recompile_material(mat)
    save(mat)
    return mat


def paint_test_blob(layer='Gravel', size=1024):
    """Paints a soft circular patch of one layer, to exercise the blend for real.

    Goes through the landscape's weightmap import rather than the paint tool, which is the only
    route open to a script.
    """
    editor = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem)
    world = editor.get_editor_world()
    landscape = unreal.GameplayStatics.get_all_actors_of_class(world, unreal.Landscape)[0]

    blob = _paint_blob_material()
    rt = _tools().create_asset('RT_MobPaintTest', ROOT + '/Tests', unreal.TextureRenderTarget2D,
                               unreal.TextureRenderTargetFactoryNew()) \
        if not EAL.does_asset_exist(ROOT + '/Tests/RT_MobPaintTest') \
        else unreal.load_asset(ROOT + '/Tests/RT_MobPaintTest')
    rt.set_editor_property('size_x', size)
    rt.set_editor_property('size_y', size)
    rt.set_editor_property('render_target_format', unreal.TextureRenderTargetFormat.RTF_RGBA8)

    unreal.RenderingLibrary.clear_render_target2d(world, rt, unreal.LinearColor(0, 0, 0, 1))
    unreal.RenderingLibrary.draw_material_to_render_target(world, rt, blob)

    ok = landscape.landscape_import_weightmap_from_render_target(rt, layer)
    _log('painted %s from render target: %s' % (layer, ok))
    return ok


# ---------------------------------------------------------------------------
# Test material
# ---------------------------------------------------------------------------

def build_layer_test_material(hex_tiling=True, dual_scale=False):
    """A single-layer material for eyeballing MF_MobLandscapeLayer on a plane.

    Compiling this is also the cheapest proof that the .ush chain resolves and that the layer
    stays inside the sampler budget.
    """
    mat = get_or_create_material(ROOT + '/Tests', 'M_MobLayerTest')
    def me(cls, x, y):
        return _expr(mat, cls, x, y)

    tex_params = {}
    y_tex = -400
    for pin, default_path in (('BC', BASE_TEX_BC), ('NRM', BASE_TEX_NRM), ('HRC', BASE_TEX_HRC)):
        if TEXTURE_ARRAYS:
            default = unreal.load_asset('%s/TA_%s_%s' % (ROOT, MASTER_NAME, pin))
            if default is None:
                _log('no TA_%s_%s to test against - pack the arrays first' % (MASTER_NAME, pin))
                return None, []
        else:
            default = unreal.load_asset(default_path)
        t = me(unreal.MaterialExpressionTextureObjectParameter, -900, y_tex)
        t.set_editor_property('parameter_name', pin)
        t.set_editor_property('texture', default)
        tex_params[pin] = t
        y_tex += 150

    uv = me(unreal.MaterialExpressionTextureCoordinate, -900, 100)
    sb_hex = me(unreal.MaterialExpressionStaticBool, -900, 250)
    sb_hex.set_editor_property('value', hex_tiling)
    sb_dual = me(unreal.MaterialExpressionStaticBool, -900, 350)
    sb_dual.set_editor_property('value', dual_scale)

    call = me(unreal.MaterialExpressionMaterialFunctionCall, -400, 0)
    call.set_editor_property('material_function', unreal.load_asset(FN_ROOT + '/MF_MobLandscapeLayer'))

    for src, pin in ((tex_params['BC'], 'BC'), (tex_params['NRM'], 'NRM'),
                     (tex_params['HRC'], 'HRC'), (uv, 'UV'),
                     (sb_hex, 'bHexTiling'), (sb_dual, 'bDualScale')):
        link(src, '', call, pin)

    MP = unreal.MaterialProperty
    MEL.connect_material_property(call, 'BaseColor', MP.MP_BASE_COLOR)
    MEL.connect_material_property(call, 'Normal', MP.MP_NORMAL)
    MEL.connect_material_property(call, 'Roughness', MP.MP_ROUGHNESS)

    _spread(MEL.get_material_expressions(mat))
    errors = MEL.recompile_material(mat)
    save(mat)
    for e in errors:
        _log('COMPILE ERROR: ' + str(e))
    _log('built M_MobLayerTest, %d error(s)' % len(errors))
    return mat, errors


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------

def build_functions():
    build_layer_function()
    build_height_blend_function()
    build_layer_weight_function()
    build_slope_rock_function()
    build_moss_function()
    build_wetness_function()

    if INCLUDE_ACCUMULATION:
        build_accumulation_function()
    if INCLUDE_TRAMPLE:
        build_trample_function()
        build_trample_apply_function()
        build_trample_offset_function()

    # The mesh-blend function samples the terrain's runtime virtual textures, so it can only exist
    # once those do.
    if BUILD_PROJECT_OUTPUTS:
        build_rvt_blend_function()
    _log('material functions done')


def build_all(recipe=None):
    """Everything a recipe can author without touching a level.

    Pass a recipe asset or its path; the Mat toolbar menu passes the one it was run from. Without
    one the module's own defaults stand, so this still runs from a bare Python console.
    """
    import mob_recipe
    import importlib as _il
    _il.reload(mob_recipe)
    _il.reload(mob_version)
    me = sys.modules[__name__]
    recipe = mob_recipe.load(recipe)
    mob_recipe.apply_landscape(me, recipe)

    if BUILD_PROJECT_OUTPUTS:
        build_rvt_assets()

    build_functions()

    # Siblings first, so the module is left describing the recipe that was asked for.
    for other in (mob_recipe.siblings(recipe, mob_recipe.LANDSCAPE) if recipe else []):
        _log('rebuilding %s, which shares these functions' % other.get_name())
        mob_recipe.apply_landscape(me, other)
        build_master_material()
        build_material_instances()

    if recipe:
        mob_recipe.apply_landscape(me, recipe)
    mat, errors = build_master_material()
    build_material_instances()
    if errors:
        _log('%d compile error(s) in the master material' % len(errors))
    return errors
