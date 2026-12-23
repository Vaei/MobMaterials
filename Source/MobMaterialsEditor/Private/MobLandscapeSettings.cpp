// Copyright (c) Jared Taylor

#include "MobLandscapeSettings.h"

#include "Materials/MaterialInterface.h"

#include UE_INLINE_GENERATED_CPP_BY_NAME(MobLandscapeSettings)

UMobLandscapeSettings::UMobLandscapeSettings()
{
	Platforms.Initialize(UMobLandscapePlatformSettings::StaticClass());
}
