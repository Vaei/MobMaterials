// Copyright (c) Jared Taylor

#include "MobRustleSubsystem.h"

#include "MobRustleDisturbanceComponent.h"
#include "MobRustleSettings.h"
#include "Engine/Engine.h"
#include "Engine/World.h"
#include "GameFramework/PlayerController.h"
#include "HAL/IConsoleManager.h"
#include "Kismet/KismetMaterialLibrary.h"
#include "Materials/MaterialParameterCollection.h"
#include "ProfilingDebugging/CpuProfilerTrace.h"

#if UE_ENABLE_DEBUG_DRAWING
#include "DrawDebugHelpers.h"
#endif

namespace
{
	static int32 GMobRustleEnable = 1;
	static FAutoConsoleVariableRef CVarMobRustleEnable(
		TEXT("mob.Rustle.Enable"), GMobRustleEnable,
		TEXT("Whether bodies moving through foliage push it about. 0 empties every slot."),
		ECVF_Scalability);

#if UE_ENABLE_DEBUG_DRAWING
	static int32 GMobRustleDebug = 0;
	static FAutoConsoleVariableRef CVarMobRustleDebug(
		TEXT("mob.Rustle.Debug"), GMobRustleDebug,
		TEXT("Draws the published rustle slots. 1 the spheres, 2 the pushes as well."),
		ECVF_Cheat);
#endif

	FName SphereParameter(int32 Slot)
	{
		return FName(*FString::Printf(TEXT("Rustle%dSphere"), Slot));
	}

	FName PushParameter(int32 Slot)
	{
		return FName(*FString::Printf(TEXT("Rustle%dPush"), Slot));
	}

	FName TailParameter(int32 Slot)
	{
		return FName(*FString::Printf(TEXT("Rustle%dTail"), Slot));
	}

	/** The share of the way to go this frame, for something that closes most of a gap in Seconds. */
	float EaseAlpha(float DeltaTime, float Seconds)
	{
		return Seconds > UE_KINDA_SMALL_NUMBER ? 1.f - FMath::Exp(-DeltaTime / Seconds) : 1.f;
	}
}

UMobRustleSubsystem* UMobRustleSubsystem::Get(const UObject* WorldContext)
{
	const UWorld* World = GEngine
		? GEngine->GetWorldFromContextObject(WorldContext, EGetWorldErrorMode::ReturnNull)
		: nullptr;
	return World ? World->GetSubsystem<UMobRustleSubsystem>() : nullptr;
}

bool UMobRustleSubsystem::DoesSupportWorldType(const EWorldType::Type WorldType) const
{
	return WorldType == EWorldType::Game || WorldType == EWorldType::PIE;
}

TStatId UMobRustleSubsystem::GetStatId() const
{
	RETURN_QUICK_DECLARE_CYCLE_STAT(UMobRustleSubsystem, STATGROUP_Tickables);
}

void UMobRustleSubsystem::Deinitialize()
{
	ClearSlots();
	Disturbers.Reset();

	Super::Deinitialize();
}

void UMobRustleSubsystem::RegisterDisturber(UMobRustleDisturbanceComponent* Disturber)
{
	if (Disturber)
	{
		Disturbers.AddUnique(Disturber);
	}
}

void UMobRustleSubsystem::UnregisterDisturber(UMobRustleDisturbanceComponent* Disturber)
{
	Disturbers.Remove(Disturber);

	// Left ringing rather than emptied. Something walking out of a bush has to leave it moving.
	const int32 Slot = FindSlotFor(Disturber);
	if (Slot != INDEX_NONE)
	{
		ReleaseSlot(Slots[Slot]);
	}
}

void UMobRustleSubsystem::ReleaseSlot(FMobRustleSlot& Slot)
{
	Slot.LastOwner = Slot.Owner;
	Slot.Owner = nullptr;
	Slot.Remaining = GetDefault<UMobRustleSettings>()->ReleaseLifetime;
}

void UMobRustleSubsystem::AddRustleImpulse(const UObject* WorldContextObject,
	const FVector& WorldLocation, float Radius, const FVector& Push)
{
	UMobRustleSubsystem* Subsystem = Get(WorldContextObject);
	if (!Subsystem || Radius <= 0.f)
	{
		return;
	}

	for (FMobRustleSlot& Slot : Subsystem->Slots)
	{
		if (Slot.Owner.IsValid() || !Slot.IsEmpty())
		{
			continue;
		}

		Slot = FMobRustleSlot();
		Slot.Location = WorldLocation;
		Slot.Tail = WorldLocation;
		Slot.Radius = Radius;
		Slot.PushTarget = Push;
		Slot.Remaining = GetDefault<UMobRustleSettings>()->ImpulseLifetime;
		return;
	}
}

int32 UMobRustleSubsystem::FindSlotFor(const UMobRustleDisturbanceComponent* Disturber) const
{
	for (int32 Index = 0; Index < NumSlots; ++Index)
	{
		if (Slots[Index].Owner.Get() == Disturber)
		{
			return Index;
		}
	}
	return INDEX_NONE;
}

void UMobRustleSubsystem::Tick(float DeltaTime)
{
	Super::Tick(DeltaTime);

	if (GMobRustleEnable == 0)
	{
		if (LastEnableApplied != 0)
		{
			ClearSlots();
			LastEnableApplied = 0;
		}
		return;
	}
	LastEnableApplied = 1;

	Disturbers.RemoveAll([](const TWeakObjectPtr<UMobRustleDisturbanceComponent>& D)
	{
		return !D.IsValid();
	});

	for (const TWeakObjectPtr<UMobRustleDisturbanceComponent>& Disturber : Disturbers)
	{
		Disturber->TickVelocity(DeltaTime);
	}

	AssignSlots();
	TickSlots(DeltaTime);
	PublishSlots();

#if UE_ENABLE_DEBUG_DRAWING
	if (GMobRustleDebug > 0)
	{
		for (const FMobRustleSlot& Slot : Slots)
		{
			if (Slot.IsEmpty())
			{
				continue;
			}
			const FColor Color = Slot.Owner.IsValid() ? FColor::Green : FColor::Yellow;
			DrawDebugSphere(GetWorld(), Slot.Location, Slot.Radius, 16, Color, false, -1.f, 0, 1.f);
			if (GMobRustleDebug > 1)
			{
				DrawDebugDirectionalArrow(GetWorld(), Slot.Location, Slot.Location + Slot.Push * 4.f,
					20.f, Color, false, -1.f, 0, 2.f);
				DrawDebugString(GetWorld(), Slot.Location, FString::Printf(TEXT("age %.2f"), Slot.Age),
					nullptr, Color, 0.f);
			}
		}
	}
#endif
}

void UMobRustleSubsystem::AssignSlots()
{
	FVector ViewLocation;
	if (!GetViewLocation(ViewLocation))
	{
		ViewLocation = FVector::ZeroVector;
	}

	// Only bodies actually doing something. A slot held by somebody standing still is a slot showing
	// nothing, because the ring under it has long since decayed - and with four of them stood about
	// a tree, there would be no room left for anything to knock it.
	const float SettleSpeed = GetDefault<UMobRustleSettings>()->SettleSpeed;

	// Nearest the view first, so in a crowd the bodies on screen are the ones moving the leaves.
	TArray<TWeakObjectPtr<UMobRustleDisturbanceComponent>> Wanted;
	Wanted.Reserve(Disturbers.Num());
	for (const TWeakObjectPtr<UMobRustleDisturbanceComponent>& Disturber : Disturbers)
	{
		if (Disturber->bEnabled && Disturber->GetSpeed() > SettleSpeed)
		{
			Wanted.Add(Disturber);
		}
	}
	Wanted.Sort([&ViewLocation](const TWeakObjectPtr<UMobRustleDisturbanceComponent>& A,
		const TWeakObjectPtr<UMobRustleDisturbanceComponent>& B)
	{
		return FVector::DistSquared(A->GetComponentLocation(), ViewLocation)
			< FVector::DistSquared(B->GetComponentLocation(), ViewLocation);
	});
	if (Wanted.Num() > NumSlots)
	{
		Wanted.SetNum(NumSlots);
	}

	// Anyone who has lost their place is released rather than cut off, for the same reason
	// unregistering releases: what leaves a bush has to leave it moving.
	for (FMobRustleSlot& Slot : Slots)
	{
		if (Slot.Owner.IsValid() && !Wanted.Contains(Slot.Owner))
		{
			ReleaseSlot(Slot);
		}
	}

	for (const TWeakObjectPtr<UMobRustleDisturbanceComponent>& Disturber : Wanted)
	{
		if (FindSlotFor(Disturber.Get()) != INDEX_NONE)
		{
			continue;
		}

		// Their own slot if it is still ringing, then an empty one. Failing both, the slot with the least
		// left in it is asked to clear, because taking it now would snap its plants upright.
		int32 Best = INDEX_NONE;
		int32 Stalest = INDEX_NONE;
		for (int32 Index = 0; Index < NumSlots; ++Index)
		{
			const FMobRustleSlot& Slot = Slots[Index];
			if (Slot.Owner.IsValid())
			{
				continue;
			}
			if (!Slot.IsEmpty() && Slot.LastOwner == Disturber)
			{
				Best = Index;
				break;
			}
			if (Slot.IsEmpty())
			{
				Best = Best == INDEX_NONE ? Index : Best;
			}
			else if (!Slot.bWanted && (Stalest == INDEX_NONE || Slot.Remaining < Slots[Stalest].Remaining))
			{
				Stalest = Index;
			}
		}

		if (Best != INDEX_NONE)
		{
			FMobRustleSlot& Slot = Slots[Best];
			if (Slot.IsEmpty())
			{
				Slot = FMobRustleSlot();
				Slot.Location = Disturber->GetComponentLocation();
				Slot.Tail = Slot.Location;
			}
			Slot.Owner = Disturber;
			Slot.bWanted = false;
		}
		else if (Stalest != INDEX_NONE)
		{
			Slots[Stalest].bWanted = true;
		}
	}
}

void UMobRustleSubsystem::TickSlots(float DeltaTime)
{
	TRACE_CPUPROFILER_EVENT_SCOPE(MobRustleSubsystem::TickSlots);

	const UMobRustleSettings* Settings = GetDefault<UMobRustleSettings>();
	const float FadeSeconds = FMath::Max(Settings->ReleaseFadeSeconds, UE_KINDA_SMALL_NUMBER);
	const float HandoverSeconds = FMath::Max(Settings->HandoverSeconds, UE_KINDA_SMALL_NUMBER);
	const float PushAlpha = EaseAlpha(DeltaTime, Settings->PushEaseSeconds);
	const float WakeAlpha = EaseAlpha(DeltaTime, Settings->WakeSeconds);

	for (FMobRustleSlot& Slot : Slots)
	{
		if (const UMobRustleDisturbanceComponent* Owner = Slot.Owner.Get())
		{
			const FVector Location = Owner->GetComponentLocation();
			Slot.Radius = Owner->GetWorldRadius();

			// Moved in one frame rather than walked there, so there is no wake between the two places.
			if (FVector::DistSquared(Location, Slot.Location) > FMath::Square(Slot.Radius * 2.f))
			{
				Slot.Tail = Location;
				Slot.Push = FVector::ZeroVector;
			}

			Slot.Location = Location;
			Slot.Tail = FMath::Lerp(Slot.Tail, Location, WakeAlpha);
			Slot.PushTarget = Owner->GetPush();
			Slot.Push = FMath::Lerp(Slot.Push, Slot.PushTarget, PushAlpha);

			// Taken back to nothing rather than set to it, because a slot that was settling still has
			// plants part of the way up.
			Slot.Age = FMath::Lerp(Slot.Age, 0.f, PushAlpha);
			Slot.Fade = FMath::Lerp(Slot.Fade, 1.f, PushAlpha);
			continue;
		}

		if (Slot.IsEmpty())
		{
			continue;
		}

		Slot.Push = FMath::Lerp(Slot.Push, Slot.PushTarget, PushAlpha);
		Slot.Age += DeltaTime;
		Slot.Remaining -= DeltaTime;
		if (Slot.bWanted)
		{
			Slot.Fade -= DeltaTime / HandoverSeconds;
		}
		else if (Slot.Remaining < FadeSeconds)
		{
			Slot.Fade = FMath::Min(Slot.Fade, Slot.Remaining / FadeSeconds);
		}

		if (Slot.Fade <= 0.f || Slot.Remaining <= 0.f)
		{
			Slot = FMobRustleSlot();
		}
	}
}

void UMobRustleSubsystem::PublishSlots() const
{
	for (int32 Index = 0; Index < NumSlots; ++Index)
	{
		const FMobRustleSlot& Slot = Slots[Index];
		SetVector(SphereParameter(Index), FLinearColor(
			Slot.Location.X, Slot.Location.Y, Slot.Location.Z, Slot.Radius));
		const FVector Push = Slot.Push * Slot.Fade;
		SetVector(PushParameter(Index), FLinearColor(Push.X, Push.Y, Push.Z, Slot.Age));
		SetVector(TailParameter(Index), FLinearColor(Slot.Tail.X, Slot.Tail.Y, Slot.Tail.Z, 0.f));
	}
}

void UMobRustleSubsystem::ClearSlots()
{
	for (FMobRustleSlot& Slot : Slots)
	{
		Slot = FMobRustleSlot();
	}
	PublishSlots();
}

bool UMobRustleSubsystem::GetViewLocation(FVector& OutLocation) const
{
	const UWorld* World = GetWorld();
	if (!World)
	{
		return false;
	}

	if (World->ViewLocationsRenderedLastFrame.Num() > 0)
	{
		OutLocation = World->ViewLocationsRenderedLastFrame[0];
		return true;
	}

	if (const APlayerController* Controller = World->GetFirstPlayerController())
	{
		FRotator Unused;
		Controller->GetPlayerViewPoint(OutLocation, Unused);
		return true;
	}

	return false;
}

UMaterialParameterCollection* UMobRustleSubsystem::GetCollection() const
{
	return GetDefault<UMobRustleSettings>()->ParameterCollection.LoadSynchronous();
}

void UMobRustleSubsystem::SetVector(FName Name, const FLinearColor& Value) const
{
	UWorld* World = GetWorld();
	if (!World)
	{
		return;
	}

	if (UMaterialParameterCollection* Collection = GetCollection())
	{
		UKismetMaterialLibrary::SetVectorParameterValue(World, Collection, Name, Value);
	}
}
