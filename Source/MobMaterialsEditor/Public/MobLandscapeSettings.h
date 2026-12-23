// Copyright (c) Jared Taylor

#pragma once

#include "CoreMinimal.h"
#include "Engine/DeveloperSettings.h"
#include "Engine/PlatformSettings.h"
#include "MobLandscapeSettings.generated.h"

class UMaterialInterface;

/** One landscape material, and what takes its place on a platform. */
USTRUCT()
struct FMobLandscapeSwap
{
	GENERATED_BODY()

	/** The material the landscape is given in the level */
	UPROPERTY(EditAnywhere, Category="Landscape")
	TSoftObjectPtr<UMaterialInterface> Material;

	/** The material it is cooked with, such as the generated MI_Name_Cached */
	UPROPERTY(EditAnywhere, Category="Landscape")
	TSoftObjectPtr<UMaterialInterface> Replacement;
};

/** What one platform's landscapes are cooked with. Empty on every platform until a project fills it in. */
UCLASS(Config=Game, DefaultConfig)
class MOBMATERIALSEDITOR_API UMobLandscapePlatformSettings : public UPlatformSettings
{
	GENERATED_BODY()

public:
	UPROPERTY(EditAnywhere, Config, Category="Landscape")
	TArray<FMobLandscapeSwap> Landscapes;
};

/** Lets a project cook lighter landscape materials for the platforms that need them. */
UCLASS(Config=Game, DefaultConfig, meta=(DisplayName="Mob Landscape"))
class MOBMATERIALSEDITOR_API UMobLandscapeSettings : public UDeveloperSettings
{
	GENERATED_BODY()

public:
	UMobLandscapeSettings();

	virtual FName GetCategoryName() const override { return TEXT("Plugins"); }

	/** The materials each platform's landscapes are cooked with instead of their own */
	UPROPERTY(EditAnywhere, Category="Landscape")
	FPerPlatformSettings Platforms;
};
