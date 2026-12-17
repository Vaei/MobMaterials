# Mobile Forward-Rendering Materials <img align="right" width=128, height=128 src="https://github.com/Vaei/MobMaterials/blob/main/Resources/Icon128.png">

Master materials for landscapes, props and foliage on the mobile forward renderer, for realistic or stylized projects. Terrain layers blend by height and don't visibly repeat, props blend into the ground under them, and rain and snow change the world from one value. You generate the masters from a recipe asset, and a feature you leave off isn't compiled.

UE5.8+

<!-- TODO(image): hero shot - terrain with layers interlocking, a rock blending into the ground, everything wet -->

## Setup

1. Clone into your project's `Plugins` folder, build and enable the plugin. The project has to be a C++ project.
2. Set the [four required project settings](https://vaei.github.io/MobMaterials/install.html#required) in `Config/DefaultEngine.ini`.
3. Make a recipe: **Content Browser > Miscellaneous > Data Asset > Mob Material Recipe**.
4. Click **Mat > Generate Materials...** on the level editor toolbar and pick the recipe. Set its **Kind**, **Output Path** and **Asset Name**, then click **Generate**. The editor freezes while it builds, from seconds for a surface to minutes for a large landscape.
5. Right-click `MI_<AssetName>_Prop` and pick **Create Material Instance**. Set `Layer0_BC`, `Layer0_NRM` and `Layer0_CRM`, and put it on a mesh.

**Test Level** in the generate window builds a level with one object per feature. The [install page](https://vaei.github.io/MobMaterials/install.html) covers the landscape and foliage paths.

Set the preview platform to Android ES3.1 or PC D3D Mobile before judging anything. SM5 and SM6 compile things that vanish at ES3.1.

## Troubleshooting

**Ground is black and mirror-smooth whatever the layers say.** `bUseRVT` is on but the landscape doesn't write the virtual texture. Run **Mat > Wire Landscape Runtime Virtual Textures**, or turn `bUseRVT` off.

**Every layer tiles at the wrong size.** The landscape was resized. Run **Mat > Fit UV Scale To Landscape...**.

**A layer won't paint.** Its layer info asset doesn't exist yet. Create it with the **+** beside the target layer in Landscape mode.

**An unpainted mesh is covered in the top layer, or soaking wet.** Vertex paint is inverted: black adds and white is neutral. Fill white, then paint black.

**Metal everywhere.** The `_CRM` blue channel is metallic. A pack with occlusion there needs `MetallicScale` at 0, or a repack with **Mat > Remap Texture Channels...**.

More on the [troubleshooting page](https://vaei.github.io/MobMaterials/troubleshooting.html).

## Documentation

**[vaei.github.io/MobMaterials](https://vaei.github.io/MobMaterials/)**, or open [`docs/index.html`](docs/index.html) from a clone. It works straight off disk.

| | |
|---|---|
| [Install](https://vaei.github.io/MobMaterials/install.html) | Plugin, project settings, your first master |
| [Building a world](https://vaei.github.io/MobMaterials/workflow.html) | The order of operations that avoids backtracking |
| [Techniques](https://vaei.github.io/MobMaterials/techniques.html) | Triplanar, hex tiling, tiling break and parallax, and when to use each |
| [Stylized](https://vaei.github.io/MobMaterials/stylized.html) / [Realistic](https://vaei.github.io/MobMaterials/realistic.html) | The two art directions, with numbers |
| [Surface](https://vaei.github.io/MobMaterials/surface.html), [Landscape](https://vaei.github.io/MobMaterials/landscape.html), [Foliage](https://vaei.github.io/MobMaterials/foliage.html), [Weather](https://vaei.github.io/MobMaterials/weather.html) | Parameters |
| [Troubleshooting](https://vaei.github.io/MobMaterials/troubleshooting.html) | Symptom to cause |

To add your own material functions to a generated master, name them on the recipe with one of the points `Layers`, `Instance`, `Weather`, `Shading`, `Output` or `WorldPositionOffset`. The generator wires them in each time it runs.

## Related

- [Mobile forward rendering guide](https://blog.daftsoftware.com/unreal-perf-maxing/), with a starter project.
- [Valorant shaders and gameplay clarity](https://technology.riotgames.com/news/valorant-shaders-and-gameplay-clarity). Valorant renders on the mobile forward path.
- [GradientTool](https://github.com/Vaei/GradientTool): gradients you can edit without touching the base material.
- [MobLights](https://github.com/Vaei/MobLights): local lights and fog for the same renderer.
- [MobFort](https://github.com/Vaei/MobFort): stylized unlit character masters.
- [MobWater](https://github.com/Vaei/MobWater): ponds, lakes, rivers and ocean.
- [ForwardRender](https://github.com/Vaei/ForwardRender): replaces the Hotpatch module from the guide above.

## License

MIT. Documentation ships IBM Plex under the SIL Open Font License 1.1, see `docs/assets/fonts/OFL.txt`.
