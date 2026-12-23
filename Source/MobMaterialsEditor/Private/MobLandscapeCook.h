// Copyright (c) Jared Taylor

#pragma once

#include "CoreMinimal.h"
#include "MobLandscapeSettings.h"

struct FEndLoadPackageContext;

namespace UE::Cook
{
	class ICookInfo;
}

/** Gives landscapes the materials their platform's Mob Landscape settings name, as they are loaded for a cook. */
class FMobLandscapeCook
{
public:
	void Start();
	void Stop();

private:
	void HandleCookStarted(UE::Cook::ICookInfo& CookInfo);
	void HandleCookFinished(UE::Cook::ICookInfo& CookInfo);
	void HandleLoaded(const FEndLoadPackageContext& Context);

	TArray<FMobLandscapeSwap> Swaps;
	FDelegateHandle StartedHandle;
	FDelegateHandle FinishedHandle;
	FDelegateHandle LoadedHandle;
};
