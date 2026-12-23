"""Reads a recipe asset and points a generator at it.

A recipe says what to author and where. Everything the generators used to hold as module
constants - output path, asset name, layer list, whether the project outputs are wired - comes
from here, so one project can carry as many masters as it needs and regenerate each on its own.

With no recipe the generators keep the defaults they were written with, so they still run straight
from the Python console.
"""

import unreal

import mob_hooks

EAL = unreal.EditorAssetLibrary

LANDSCAPE = 'Landscape'
SURFACE = 'Surface'


def load(recipe):
    """Takes a path or an asset and returns the asset, or None."""
    if recipe is None:
        return None
    if isinstance(recipe, str):
        return unreal.load_asset(recipe) if EAL.does_asset_exist(recipe) else None
    return recipe


def kind(recipe):
    """'Landscape' or 'Surface'.

    An enum stringifies as "<MobMaterialKind.SURFACE: 1>", so match on the name appearing rather
    than on either end of it.
    """
    return SURFACE if 'SURFACE' in str(recipe.get_editor_property('kind')).upper() else LANDSCAPE


def siblings(recipe, want_kind):
    """Other recipes of the same kind writing to the same folder, and so sharing its functions.

    Rebuilding a material function leaves every master already calling it holding stale input
    bindings - the errors read as "Missing B input" on a switch nowhere near the function - so a
    master that shares functions with the one being authored has to be rebuilt in the same pass.
    """
    registry = unreal.AssetRegistryHelpers.get_asset_registry()
    root = _dir(recipe, 'output_path')
    found = []
    for asset in registry.get_assets_by_class(
            unreal.TopLevelAssetPath('/Script/MobMaterials', 'MobMaterialRecipe'), False):
        other = unreal.load_asset(str(asset.package_name))
        if other is None or other == recipe:
            continue
        if kind(other) == want_kind and _dir(other, 'output_path') == root:
            found.append(other)
    return found


def _dir(recipe, name, default=''):
    try:
        path = recipe.get_editor_property(name)
    except Exception:
        return default
    text = str(path.get_editor_property('path') if path else '').strip().rstrip('/')
    return text or default


def _collection(recipe, name):
    """The path of a parameter collection property, without its object suffix.

    The property resolves to the loaded collection, whose repr ends in its class name, so parsing
    the string is a trap: ask the object for its path and drop the suffix.
    """
    try:
        collection = recipe.get_editor_property(name)
    except Exception:
        return ''
    if collection is None:
        return ''
    try:
        path = str(collection.get_path_name())
    except Exception:
        try:
            path = str(collection.to_soft_object_path().to_string())
        except Exception:
            return ''
    return path.split('.')[0].strip()


def _apply_weather(module, recipe):
    """The collection carrying wetness and how much has fallen. Shared by both kinds of master."""
    path = _collection(recipe, 'weather_collection')
    # Unset: put one beside the master rather than in the plugin, and hand the recipe back so the
    # generator can fill the field in once it has created it.
    module.WEATHER_MPC = path or ('%s/MPC_%sWeather' % (module.ROOT, module.MASTER_NAME))
    module.RECIPE = recipe


def _apply_trample(module, recipe):
    module.INCLUDE_TRAMPLE = bool(recipe.get_editor_property('trample'))

    # Unset: the plugin's own, deliberately not one per master. A volume writes one collection, so
    # the terrain and everything standing on it have to be reading the same one or only one of them
    # gets prints. The generator hands the recipe back pointed at whichever it used.
    module.TRAMPLE_MPC = _collection(recipe, 'trample_collection') or module.TRAMPLE_MPC
    module.RECIPE = recipe


def _apply_rustle(module, recipe):
    module.INCLUDE_RUSTLE = bool(recipe.get_editor_property('rustle'))

    # Unset: the plugin's own, for the same reason trample uses one collection. Two plants near the
    # same body reading different collections means only one of them moves.
    module.RUSTLE_MPC = _collection(recipe, 'rustle_collection') or module.RUSTLE_MPC
    module.RECIPE = recipe


def _apply_hooks(recipe):
    """Project material functions spliced into the master as it is generated.

    Read onto mob_hooks rather than onto the generator, because both generators splice them the
    same way and neither owns the list.
    """
    mob_hooks.reset()
    for entry in (recipe.get_editor_property('hooks') or []):
        function = entry.get_editor_property('function')
        if function is None:
            continue
        point = mob_hooks.point_from_enum(entry.get_editor_property('point'))
        if point is None:
            mob_hooks._log('hook %s: unknown point, skipped' % function.get_name())
            continue
        switch = str(entry.get_editor_property('switch_name') or '')
        mob_hooks.HOOKS.append({
            'function': function,
            'point': point,
            # An unset FName reads back as "None", which is a perfectly good parameter name and so
            # cannot be told from one an artist typed by asking the string.
            'switch': '' if switch in ('', 'None') else switch,
            'switch_default': bool(entry.get_editor_property('switch_default')),
            'switch_group': str(entry.get_editor_property('switch_group') or 'Project'),
        })


def _apply_common(module, recipe):
    root = _dir(recipe, 'output_path', module.ROOT)
    module.ROOT = root

    # Functions live beside the master they serve. Two recipes sharing an output path share one
    # copy; two pointing elsewhere each get their own and stay independent.
    module.FN_ROOT = root + '/Functions'

    name = str(recipe.get_editor_property('asset_name') or '').strip()
    if name:
        module.MASTER_NAME = name
    return module


def apply_landscape(module, recipe):
    recipe = load(recipe)
    if recipe is None:
        mob_hooks.reset()
        module._log('no recipe, using script defaults')
        return module

    _apply_common(module, recipe)
    _apply_hooks(recipe)

    layers = recipe.get_editor_property('layers') or []
    parsed = []
    trample = {}
    bordered = set()
    for entry in layers:
        layer = str(entry.get_editor_property('name'))
        if not layer or layer == 'None':
            continue
        parsed.append((layer,
                       str(entry.get_editor_property('physical_surface')),
                       str(entry.get_editor_property('physical_material'))))
        if entry.get_editor_property('edge_border'):
            bordered.add(layer)
        override = bool(entry.get_editor_property('override_trample_look'))
        trample[layer] = (float(entry.get_editor_property('trample_strength')),
                          float(entry.get_editor_property('trample_darkening')) if override else None,
                          float(entry.get_editor_property('trample_roughness_target')) if override else None)
    if parsed:
        module.LAYERS = parsed
        module.LAYER_TRAMPLE = trample

    module.BUILD_PROJECT_OUTPUTS = bool(recipe.get_editor_property('build_project_outputs'))
    module.RVT_DIR = _dir(recipe, 'runtime_virtual_texture_path', module.RVT_DIR)
    module.PHYSMAT_DIR = _dir(recipe, 'physical_material_path', module.PHYSMAT_DIR)
    module.LAYERINFO_DIR = _dir(recipe, 'layer_info_path', module.LAYERINFO_DIR)
    module.GRASS_DIR = _dir(recipe, 'grass_type_path', module.GRASS_DIR)

    # Built from RVT_DIR when the module was imported, so they have to be rebuilt after it moves.
    module.RVT_TERRAIN = module.RVT_DIR + '/RVT_' + module.MASTER_NAME
    module.RVT_HEIGHT = module.RVT_DIR + '/RVT_' + module.MASTER_NAME + 'Height'

    module.INCLUDE_DEBUG = bool(recipe.get_editor_property('landscape_debug_views'))

    module.TEXTURE_ARRAYS = bool(recipe.get_editor_property('texture_array_layers'))
    module.LAYER_TEXTURE_ROOT = _dir(recipe, 'layer_texture_root', module.LAYER_TEXTURE_ROOT)

    module.INCLUDE_ACCUMULATION = bool(recipe.get_editor_property('landscape_accumulation'))
    module.INCLUDE_SHAPED_EDGES = bool(recipe.get_editor_property('landscape_shaped_edges'))
    module.BORDERED_LAYERS = bordered
    border = str(recipe.get_editor_property('edge_border_layer'))
    module.BORDER_LAYER = None if border in ('', 'None') else border
    if module.BORDER_LAYER and module.BORDER_LAYER not in [entry[0] for entry in module.LAYERS]:
        module._log('no layer named %s, so edges get no border' % border)
        module.BORDER_LAYER = None
    _apply_weather(module, recipe)
    _apply_trample(module, recipe)

    module._log('%s: %d layer(s), %s, project outputs %s'
                % (module.MASTER_NAME, len(module.LAYERS), module.ROOT,
                   'on' if module.BUILD_PROJECT_OUTPUTS else 'off'))
    module._log('  debug %s, texture arrays %s, shaped edges %s'
                % ('on' if module.INCLUDE_DEBUG else 'off',
                   'on' if module.TEXTURE_ARRAYS else 'off',
                   'on' if module.INCLUDE_SHAPED_EDGES else 'off'))
    module._log('  weather %s' % module.WEATHER_MPC)
    module._log('  accumulation %s, trample %s'
                % ('on' if module.INCLUDE_ACCUMULATION else 'off',
                   module.TRAMPLE_MPC if module.INCLUDE_TRAMPLE else 'off'))
    return module


def apply_surface(module, recipe):
    recipe = load(recipe)
    if recipe is None:
        mob_hooks.reset()
        module._log('no recipe, using script defaults')
        return module

    _apply_common(module, recipe)
    _apply_hooks(recipe)

    _apply_weather(module, recipe)
    _apply_trample(module, recipe)
    module.INCLUDE_DETAIL = bool(recipe.get_editor_property('detail_maps'))
    module.INCLUDE_TILE_BREAK = bool(recipe.get_editor_property('distance_tiling_break'))
    module.INCLUDE_PARALLAX = bool(recipe.get_editor_property('parallax'))
    module.INCLUDE_PRIMITIVE_DATA = bool(recipe.get_editor_property('primitive_data'))
    module.INCLUDE_DEBUG = bool(recipe.get_editor_property('debug_views'))
    module.FOLIAGE = bool(recipe.get_editor_property('foliage'))
    # Foliage wins: a plant is never glass, and the recipe greys the option out under it.
    module.GLASS = bool(recipe.get_editor_property('glass')) and not module.FOLIAGE
    module.INCLUDE_ACCUMULATION = bool(recipe.get_editor_property('accumulation'))
    module.INCLUDE_RIPPLES = bool(recipe.get_editor_property('rain_ripples'))
    _apply_rustle(module, recipe)

    module._log('%s: %s, weather %s, detail %s'
                % (module.MASTER_NAME, module.ROOT, module.WEATHER_MPC,
                   'on' if module.INCLUDE_DETAIL else 'off'))
    module._log('  tiling break %s, parallax %s'
                % ('on' if module.INCLUDE_TILE_BREAK else 'off',
                   'on' if module.INCLUDE_PARALLAX else 'off'))
    module._log('  primitive data %s, debug %s'
                % ('on' if module.INCLUDE_PRIMITIVE_DATA else 'off',
                   'on' if module.INCLUDE_DEBUG else 'off'))
    if module.FOLIAGE:
        module._log('  foliage: masked, two sided, wind, rustle %s'
                    % (module.RUSTLE_MPC if module.INCLUDE_RUSTLE else 'off'))
    if module.GLASS:
        module._log('  glass: translucent, two sided, surface forward shading')
    return module
