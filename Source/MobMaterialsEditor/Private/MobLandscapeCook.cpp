// Copyright (c) Jared Taylor

#include "MobLandscapeCook.h"

#include "Engine/PlatformSettingsManager.h"
#include "Interfaces/ITargetPlatform.h"
#include "LandscapeComponent.h"
#include "LandscapeProxy.h"
#include "Materials/MaterialInterface.h"
#include "MobLandscapeSettings.h"
#include "ProfilingDebugging/CpuProfilerTrace.h"
#include "UObject/ICookInfo.h"
#include "UObject/Package.h"
#include "UObject/UObjectGlobals.h"
#include "UObject/UObjectHash.h"

DEFINE_LOG_CATEGORY_STATIC(LogMobLandscape, Log, All);

void FMobLandscapeCook::Start()
{
	StartedHandle = UE::Cook::FDelegates::CookStarted.AddRaw(this, &FMobLandscapeCook::HandleCookStarted);
	FinishedHandle = UE::Cook::FDelegates::CookFinished.AddRaw(this, &FMobLandscapeCook::HandleCookFinished);
}

void FMobLandscapeCook::Stop()
{
	UE::Cook::FDelegates::CookStarted.Remove(StartedHandle);
	UE::Cook::FDelegates::CookFinished.Remove(FinishedHandle);
	FCoreUObjectDelegates::OnEndLoadPackage.Remove(LoadedHandle);
}

void FMobLandscapeCook::HandleCookStarted(UE::Cook::ICookInfo& CookInfo)
{
	// An editor that cooks keeps its loaded levels, and would go on showing the replacement
	if (!IsRunningCookCommandlet())
	{
		return;
	}

	const TArray<const ITargetPlatform*> Platforms = CookInfo.GetSessionPlatforms();
	for (const ITargetPlatform* Platform : Platforms)
	{
		const UMobLandscapePlatformSettings* Settings = Cast<UMobLandscapePlatformSettings>(UPlatformSettingsManager::Get().GetSettingsForPlatform(
			UMobLandscapePlatformSettings::StaticClass(), FName(*Platform->IniPlatformName())));
		if (!Settings || Settings->Landscapes.IsEmpty())
		{
			continue;
		}
		if (Platforms.Num() > 1)
		{
			UE_LOG(LogMobLandscape, Warning, TEXT("%s has its own landscape materials, which only apply when it is cooked on its own"), *Platform->IniPlatformName());
			continue;
		}
		Swaps = Settings->Landscapes;
		LoadedHandle = FCoreUObjectDelegates::OnEndLoadPackage.AddRaw(this, &FMobLandscapeCook::HandleLoaded);
	}
}

void FMobLandscapeCook::HandleCookFinished(UE::Cook::ICookInfo& CookInfo)
{
	FCoreUObjectDelegates::OnEndLoadPackage.Remove(LoadedHandle);
	LoadedHandle.Reset();
	Swaps.Reset();
}

void FMobLandscapeCook::HandleLoaded(const FEndLoadPackageContext& Context)
{
	TRACE_CPUPROFILER_EVENT_SCOPE(MobLandscapeCook::HandleLoaded);

	for (const UPackage* Package : Context.LoadedPackages)
	{
		if (!Package)
		{
			continue;
		}
		TArray<UObject*> Objects;
		GetObjectsWithPackage(Package, Objects);
		for (UObject* Object : Objects)
		{
			ALandscapeProxy* Landscape = Cast<ALandscapeProxy>(Object);
			if (!Landscape || Landscape->IsTemplate() || !Landscape->LandscapeMaterial)
			{
				continue;
			}
			const FMobLandscapeSwap* Swap = Swaps.FindByPredicate([Landscape](const FMobLandscapeSwap& Each)
			{
				return Each.Material.ToSoftObjectPath() == FSoftObjectPath(Landscape->LandscapeMaterial);
			});
			if (!Swap)
			{
				continue;
			}
			UMaterialInterface* Replacement = Swap->Replacement.LoadSynchronous();
			if (!Replacement)
			{
				UE_LOG(LogMobLandscape, Error, TEXT("%s names a landscape material that doesn't load: %s"), *Package->GetName(), *Swap->Replacement.ToString());
				continue;
			}
			Landscape->LandscapeMaterial = Replacement;
			for (ULandscapeComponent* Component : Landscape->LandscapeComponents)
			{
				// The hash follows the master material, which both share, so it can't tell them apart
				Component->MobileDataSourceHash.Invalidate();
				Component->MobileMaterialInterfaces.Reset();
				Component->UpdateMaterialInstances();
			}
			UE_LOG(LogMobLandscape, Display, TEXT("%s is cooked with %s"), *Package->GetName(), *Replacement->GetName());
		}
	}
}
