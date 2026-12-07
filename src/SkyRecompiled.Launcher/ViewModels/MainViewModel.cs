using System;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using Avalonia;
using Avalonia.Platform.Storage;
using Avalonia.Threading;
using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;
using SkyRecompiled.Launcher.Models;
using SkyRecompiled.Launcher.Services;

namespace SkyRecompiled.Launcher.ViewModels;

public partial class MainViewModel : ViewModelBase
{
    private Process? _activeProcess;
    private CancellationTokenSource? _verifyCts;

    private string? _preferredStartupProfileId;

    public MainViewModel()
    {
        Mods = new ModsViewModel();
        Settings = new SettingsViewModel();
        LogsSaves = new LogsSavesViewModel();

        EnabledModCount = Mods.EnabledCount;
        Mods.OnEnabledModCountChanged = count => EnabledModCount = count;

        Settings.OnSettingsSaved = RefreshEnvironmentSummary;
        LogsSaves.OnSaveStateChanged = RefreshEnvironmentSummary;

        RefreshEnvironmentSummary();

        try
        {
            var remembered = RomPreparationService.LoadSavedRomPath();
            _preferredStartupProfileId = RomPreparationService.LoadSavedCustomProfileId();
            if (!string.IsNullOrEmpty(remembered) && File.Exists(remembered))
            {
                _ = InitializeSavedRomAsync(remembered);
            }
        }
        catch
        {
            // Gracefully ignore startup read errors
        }
    }

    public ModsViewModel Mods { get; }
    public SettingsViewModel Settings { get; }
    public LogsSavesViewModel LogsSaves { get; }

    [ObservableProperty]
    [NotifyPropertyChangedFor(nameof(IsPlayTab))]
    [NotifyPropertyChangedFor(nameof(IsModsTab))]
    [NotifyPropertyChangedFor(nameof(IsSettingsTab))]
    [NotifyPropertyChangedFor(nameof(IsLogsSavesTab))]
    private int _selectedTabIndex;

    public bool IsPlayTab => SelectedTabIndex == 0;
    public bool IsModsTab => SelectedTabIndex == 1;
    public bool IsSettingsTab => SelectedTabIndex == 2;
    public bool IsLogsSavesTab => SelectedTabIndex == 3;

    [ObservableProperty]
    [NotifyCanExecuteChangedFor(nameof(LaunchGameCommand))]
    [NotifyCanExecuteChangedFor(nameof(BuildCustomProfileCommand))]
    private string? _romPath;

    [ObservableProperty]
    private string _romRegion = "None";

    [ObservableProperty]
    private string _romSha1 = "";

    [ObservableProperty]
    private string _romSizeText = "—";

    [ObservableProperty]
    [NotifyCanExecuteChangedFor(nameof(LaunchGameCommand))]
    [NotifyCanExecuteChangedFor(nameof(BuildCustomProfileCommand))]
    private bool _isRomValid;

    [ObservableProperty]
    [NotifyPropertyChangedFor(nameof(IsCleanVerifiedRom))]
    private bool _isRomLoaded;

    [ObservableProperty]
    [NotifyPropertyChangedFor(nameof(IsCustomAsmRom))]
    [NotifyPropertyChangedFor(nameof(IsCleanVerifiedRom))]
    [NotifyPropertyChangedFor(nameof(HasCustomOverlay36))]
    [NotifyPropertyChangedFor(nameof(CustomProfileSummaryText))]
    private CustomAsmProfile? _activeCustomProfile;

    [ObservableProperty]
    [NotifyCanExecuteChangedFor(nameof(BuildCustomProfileCommand))]
    private bool _isCustomRomPromptVisible;

    [ObservableProperty]
    private int _selectedCustomBuildRegionIndex;

    [ObservableProperty]
    private string _customProfileNameInput = "";

    public string[] CustomBuildRegionChoices { get; } = { "NA", "EU" };

    public bool IsCustomAsmRom => ActiveCustomProfile != null;
    public bool IsCleanVerifiedRom => IsRomLoaded && ActiveCustomProfile == null;
    public bool HasCustomOverlay36 => ActiveCustomProfile?.HasOverlay36 == true;
    public string CustomProfileSummaryText => ActiveCustomProfile != null
        ? CustomAsmProfileService.FormatProfileSummary(ActiveCustomProfile)
        : string.Empty;

    [ObservableProperty]
    [NotifyCanExecuteChangedFor(nameof(LaunchGameCommand))]
    [NotifyCanExecuteChangedFor(nameof(CancelVerificationCommand))]
    [NotifyCanExecuteChangedFor(nameof(BuildCustomProfileCommand))]
    [NotifyPropertyChangedFor(nameof(CanChangeRom))]
    private bool _isProcessing;

    [ObservableProperty]
    [NotifyCanExecuteChangedFor(nameof(LaunchGameCommand))]
    [NotifyCanExecuteChangedFor(nameof(StopGameCommand))]
    [NotifyCanExecuteChangedFor(nameof(BuildCustomProfileCommand))]
    [NotifyPropertyChangedFor(nameof(CanChangeRom))]
    private bool _isGameRunning;

    public bool CanChangeRom => !IsProcessing && !IsGameRunning;

    [ObservableProperty]
    private double _progressValue;

    [ObservableProperty]
    private string _progressText = "Ready";

    [ObservableProperty]
    private string _statusMessage = "Select your Explorers of Sky Nintendo DS ROM (.nds) to begin.";

    [ObservableProperty]
    [NotifyPropertyChangedFor(nameof(HasEnabledMods))]
    private int _enabledModCount;

    public bool HasEnabledMods => EnabledModCount > 0;

    [ObservableProperty]
    private bool _isRunnerFound;

    [ObservableProperty]
    private string _runnerPathDisplay = "Not located";

    [ObservableProperty]
    private string _configPathDisplay = "Not located";

    [ObservableProperty]
    private string _runnerStatusSummary = "Checking engine binaries...";

    [ObservableProperty]
    private string _saveSummaryText = "No save file yet";

    [ObservableProperty]
    private string _runtimeSummaryText = "";

    public string UserStorageDir => RomPreparationService.GetUserStorageDir();

    partial void OnIsGameRunningChanged(bool value)
    {
        LogsSaves.IsGameRunning = value;
    }

    public void WireClipboard(Func<string, Task<bool>> copyHandler)
    {
        LogsSaves.CopyToClipboardAsync = copyHandler;
    }

    [RelayCommand]
    public void SelectTab(string tabName)
    {
        SelectedTabIndex = tabName.ToLowerInvariant() switch
        {
            "play" => 0,
            "mods" => 1,
            "settings" => 2,
            "logs" or "saves" or "logssaves" => 3,
            _ => 0,
        };
    }

    [RelayCommand]
    public void RefreshEnvironmentSummary()
    {
        if (ActiveCustomProfile != null)
        {
            var customRunnerExists = File.Exists(ActiveCustomProfile.RunnerPath);
            string? resolvedConfig = null;
            string? configErr = null;
            try
            {
                resolvedConfig = RomPreparationService.LocateConfigPath();
            }
            catch (Exception ex)
            {
                configErr = ex.Message;
            }
            if (customRunnerExists && resolvedConfig != null)
            {
                IsRunnerFound = true;
                RunnerPathDisplay = ActiveCustomProfile.RunnerPath;
                ConfigPathDisplay = resolvedConfig;
                RunnerStatusSummary = $"Custom ASM Ready ({Path.GetFileName(Path.GetDirectoryName(ActiveCustomProfile.RunnerPath))})";
            }
            else
            {
                IsRunnerFound = false;
                RunnerPathDisplay = customRunnerExists ? ActiveCustomProfile.RunnerPath : "Missing";
                ConfigPathDisplay = resolvedConfig ?? "Missing";
                RunnerStatusSummary = !customRunnerExists
                    ? $"Custom runner missing: {ActiveCustomProfile.RunnerPath}"
                    : (configErr ?? "Cartridge config missing");
            }
        }
        else if (RomPreparationService.TryLocateEngineBinaries(out var runner, out var config, out var err) &&
                 runner != null && config != null)
        {
            IsRunnerFound = true;
            RunnerPathDisplay = runner;
            ConfigPathDisplay = config;
            RunnerStatusSummary = $"Engine Ready ({Path.GetFileName(runner)})";
        }
        else
        {
            IsRunnerFound = false;
            RunnerPathDisplay = "Missing";
            ConfigPathDisplay = "Missing";
            RunnerStatusSummary = err ?? "Engine binary not found";
        }

        try
        {
            var activeSavesDir = ActiveCustomProfile != null
                ? RomPreparationService.GetProfileSavesDir(ActiveCustomProfile.ProfileId)
                : null;
            var activeSavestatesDir = ActiveCustomProfile != null
                ? RomPreparationService.GetProfileSavestatesDir(ActiveCustomProfile.ProfileId)
                : null;
            var saveInfo = SaveManagementService.InspectSave(activeSavesDir, activeSavestatesDir);
            SaveSummaryText = !saveInfo.Exists
                ? "No pmdsky.sav yet (created on first save)"
                : saveInfo.IsValidEepromSize
                    ? $"128 KiB EEPROM OK • {saveInfo.SavestateCount} savestate(s)"
                    : $"Size mismatch ({saveInfo.SizeBytes} B) • {saveInfo.SavestateCount} savestate(s)";
        }
        catch (Exception ex)
        {
            SaveSummaryText = $"Save inspection unavailable ({ex.Message})";
        }

        RuntimeSummaryText = SkySettingsService.FormatSummary(Settings.BuildRuntimeSettings());
    }

    private async Task InitializeSavedRomAsync(string path)
    {
        await VerifyAndApplyRomAsync(path, "Verifying remembered ROM...", preservePreviousOnCancel: false);
    }

    private async Task VerifyAndApplyRomAsync(
        string chosenPath,
        string startLabel,
        bool preservePreviousOnCancel,
        string? preferredRegion = null)
    {
        _verifyCts?.Cancel();
        _verifyCts?.Dispose();
        var cts = new CancellationTokenSource();
        _verifyCts = cts;

        IsProcessing = true;
        ProgressValue = 0;
        ProgressText = startLabel;

        var progress = new Progress<(double Progress, string Status)>(p =>
        {
            ProgressValue = p.Progress;
            ProgressText = p.Status;
        });

        try
        {
            var info = await RomPreparationService.VerifyRomAsync(chosenPath, progress, cts.Token);
            if (!cts.IsCancellationRequested && ReferenceEquals(_verifyCts, cts))
            {
                string? startupRegion = preferredRegion;
                if (startupRegion == null && !string.IsNullOrEmpty(_preferredStartupProfileId))
                {
                    startupRegion = _preferredStartupProfileId.StartsWith("custom_eu_", StringComparison.Ordinal)
                        ? "EU"
                        : _preferredStartupProfileId.StartsWith("custom_us_", StringComparison.Ordinal)
                            ? "NA"
                            : null;
                    _preferredStartupProfileId = null;
                }
                ApplyRomInfo(info, preferredRegion: startupRegion);
            }
        }
        catch (OperationCanceledException)
        {
            ProgressText = IsRomValid ? "Ready to Play" : "Verification Cancelled";
            ProgressValue = IsRomValid ? 100 : 0;
            if (!preservePreviousOnCancel)
                StatusMessage = "ROM verification cancelled.";
        }
        catch (Exception ex)
        {
            StatusMessage = $"Error verifying ROM: {ex.Message}";
            ProgressText = "Error";
            if (!preservePreviousOnCancel)
                IsRomValid = false;
        }
        finally
        {
            if (ReferenceEquals(_verifyCts, cts))
            {
                _verifyCts = null;
                IsProcessing = false;
            }
            cts.Dispose();
        }
    }

    private void ApplyRomInfo(RomInfo info, string? preferredRegion = null)
    {
        RomPath = info.Path;
        RomRegion = info.Region;
        RomSha1 = info.Sha1;
        RomSizeText = info.SizeBytes > 0 ? $"{info.SizeBytes / (1024.0 * 1024.0):0.##} MiB ({info.SizeBytes:N0} B)" : "—";

        if (info.IsValid)
        {
            ActiveCustomProfile = null;
            IsCustomRomPromptVisible = false;
            IsRomValid = true;
            IsRomLoaded = true;
            LogsSaves.SetActiveSaveContext(
                RomPreparationService.GetSavesDir(),
                RomPreparationService.GetSavestatesDir(),
                "Clean Profile");
            StatusMessage = $"Verified Clean ROM: Pokémon Mystery Dungeon: Explorers of Sky [{info.Region}]";
            ProgressText = "Ready to Play";
            ProgressValue = 100;
            RomPreparationService.SaveRomSelection(info.Path);
        }
        else
        {
            var matchedProfile = CustomAsmProfileService.FindProfileByRomSha1(
                info.Sha1, preferredRegion: preferredRegion);
            if (matchedProfile != null && matchedProfile.IsRunnerAvailable)
            {
                ActiveCustomProfile = matchedProfile;
                IsCustomRomPromptVisible = false;
                RomRegion = matchedProfile.Region;
                IsRomValid = true;
                IsRomLoaded = true;
                LogsSaves.SetActiveSaveContext(
                    RomPreparationService.GetProfileSavesDir(matchedProfile.ProfileId),
                    RomPreparationService.GetProfileSavestatesDir(matchedProfile.ProfileId),
                    $"Custom ASM: {matchedProfile.Name}");
                StatusMessage = $"Verified Custom ASM Profile '{matchedProfile.Name}' [{matchedProfile.Region}] (Fixed-address hooks disabled; isolated save profile active).";
                ProgressText = "Ready to Play";
                ProgressValue = 100;
                RomPreparationService.SaveRomSelection(info.Path, matchedProfile.ProfileId);
            }
            else
            {
                ActiveCustomProfile = null;
                IsRomValid = false;
                IsRomLoaded = false;
                IsCustomRomPromptVisible = !string.IsNullOrEmpty(info.Sha1);
                LogsSaves.SetActiveSaveContext(
                    RomPreparationService.GetSavesDir(),
                    RomPreparationService.GetSavestatesDir(),
                    "Clean Profile");
                CustomProfileNameInput = string.IsNullOrWhiteSpace(info.Path)
                    ? ""
                    : Path.GetFileNameWithoutExtension(info.Path);
                StatusMessage = matchedProfile != null
                    ? $"Custom ASM profile '{matchedProfile.Name}' matched SHA-1, but its runner binary is missing ({matchedProfile.RunnerPath}). Rebuild or import profile.json."
                    : "Unrecognized ROM SHA-1. For clean play, pick a verified USA/EU dump; for a SkyTemple ASM hack, explicitly opt in below to build an isolated Custom ASM Profile.";
                ProgressText = matchedProfile != null ? "Custom Runner Missing" : "Verification Failed";
                ProgressValue = 0;
            }
        }
        RefreshEnvironmentSummary();
    }

    private bool CanBuildCustomProfile()
        => IsCustomRomPromptVisible && !IsRomValid && !IsProcessing && !IsGameRunning && !string.IsNullOrEmpty(RomPath);

    [RelayCommand(CanExecute = nameof(CanBuildCustomProfile))]
    public async Task BuildCustomProfileAsync()
    {
        if (string.IsNullOrEmpty(RomPath) || IsGameRunning || IsProcessing)
            return;

        var buildRomPath = RomPath;
        var region = SelectedCustomBuildRegionIndex == 1 ? "EU" : "NA";
        _verifyCts?.Cancel();
        _verifyCts?.Dispose();
        var cts = new CancellationTokenSource();
        _verifyCts = cts;

        IsProcessing = true;
        ProgressValue = 20;
        ProgressText = $"Building Custom ASM Profile ({region})...";
        StatusMessage = "Running prepare_rom.py + nds_recompile + isolated runner build (fixed hooks disabled)...";

        try
        {
            var result = await CustomAsmProfileService.BuildCustomProfileAsync(
                buildRomPath,
                region,
                CustomProfileNameInput,
                line => LogsSaves.AppendLogLine(line),
                ct: cts.Token);
            if (cts.IsCancellationRequested || !ReferenceEquals(_verifyCts, cts) ||
                !string.Equals(RomPath, buildRomPath, StringComparison.Ordinal))
            {
                return;
            }

            if (result.Succeeded && result.Profile != null)
            {
                var info = await RomPreparationService.VerifyRomAsync(buildRomPath, ct: cts.Token);
                if (cts.IsCancellationRequested || !ReferenceEquals(_verifyCts, cts) ||
                    !string.Equals(RomPath, buildRomPath, StringComparison.Ordinal))
                {
                    return;
                }
                ApplyRomInfo(info, preferredRegion: region);
                if (IsRomValid && ActiveCustomProfile?.ProfileId == result.Profile.ProfileId)
                    StatusMessage = result.Message;
            }
            else
            {
                ProgressValue = 0;
                ProgressText = "Custom Build Failed";
                StatusMessage = result.Message;
            }
        }
        catch (OperationCanceledException)
        {
            ProgressValue = 0;
            ProgressText = "Build Cancelled";
            StatusMessage = "Custom ASM profile build cancelled.";
        }
        catch (Exception ex)
        {
            ProgressValue = 0;
            ProgressText = "Custom Build Error";
            StatusMessage = $"Custom ASM build error: {ex.Message}";
        }
        finally
        {
            if (ReferenceEquals(_verifyCts, cts))
            {
                _verifyCts = null;
                IsProcessing = false;
            }
            cts.Dispose();
        }
    }

    public async Task ImportCustomProfileAsync(IStorageProvider? storageProvider)
    {
        if (storageProvider == null || IsGameRunning || IsProcessing)
            return;

        try
        {
            var files = await storageProvider.OpenFilePickerAsync(new FilePickerOpenOptions
            {
                Title = "Select Custom ASM profile.json",
                AllowMultiple = false,
                FileTypeFilter = new FilePickerFileType[]
                {
                    new("Custom ASM Profile (profile.json)") { Patterns = new[] { "*.json" } },
                    new("All Files (*.*)") { Patterns = new[] { "*.*" } },
                },
            });
            if (files.Count == 0)
                return;

            var chosenProfilePath = files[0].Path.LocalPath;
            var profileContent = File.ReadAllText(chosenProfilePath);
            if (!CustomAsmProfileService.TryParseProfileJson(profileContent, chosenProfilePath, out var candidate, out var loadErr) || candidate == null)
            {
                StatusMessage = loadErr ?? "Invalid custom ASM profile JSON.";
                return;
            }
            if (!CustomAsmProfileService.IsTrustedRunnerPath(candidate.RunnerPath))
            {
                StatusMessage = $"Refusing to import profile with untrusted runner_path outside SkyRecompiled build/app directories: {candidate.RunnerPath}";
                return;
            }

            var registered = CustomAsmProfileService.RegisterProfileFromContent(profileContent, chosenProfilePath);
            if (!string.IsNullOrEmpty(RomSha1) &&
                !string.Equals(RomSha1, registered.RomSha1, StringComparison.OrdinalIgnoreCase))
            {
                StatusMessage = $"Imported profile '{registered.Name}' expects ROM SHA-1 {registered.RomSha1}, which does not match selected ROM {RomSha1}.";
                return;
            }

            if (string.IsNullOrEmpty(RomPath) && !string.IsNullOrEmpty(registered.RomPath) && File.Exists(registered.RomPath))
            {
                await VerifyAndApplyRomAsync(
                    registered.RomPath,
                    "Verifying custom ROM from profile...",
                    preservePreviousOnCancel: false,
                    preferredRegion: registered.Region);
                return;
            }

            var currentRomPath = RomPath;
            if (!string.IsNullOrEmpty(currentRomPath) && File.Exists(currentRomPath))
            {
                await VerifyAndApplyRomAsync(
                    currentRomPath,
                    "Verifying ROM against imported profile...",
                    preservePreviousOnCancel: IsRomValid,
                    preferredRegion: registered.Region);
            }
            else
            {
                StatusMessage = $"Registered Custom ASM profile '{registered.Name}'. Select its matching .nds ROM ({registered.RomSha1[..12]}...) to play.";
            }
        }
        catch (Exception ex)
        {
            StatusMessage = $"Failed to import profile.json: {ex.Message}";
        }
    }

    private bool CanCancelVerification() => IsProcessing && _verifyCts != null;

    [RelayCommand(CanExecute = nameof(CanCancelVerification))]
    public void CancelVerification()
    {
        _verifyCts?.Cancel();
    }

    [RelayCommand]
    public async Task PickRomAsync(IStorageProvider? storageProvider)
    {
        if (storageProvider == null || IsGameRunning) return;

        var fileTypes = new FilePickerFileType[]
        {
            new("Nintendo DS ROM (*.nds)")
            {
                Patterns = new[] { "*.nds", "*.NDS" },
            },
            new("All Files (*.*)")
            {
                Patterns = new[] { "*.*" },
            },
        };

        var files = await storageProvider.OpenFilePickerAsync(new FilePickerOpenOptions
        {
            Title = "Select your legally owned Pokémon Mystery Dungeon: Explorers of Sky ROM",
            AllowMultiple = false,
            FileTypeFilter = fileTypes,
        });

        if (files.Count > 0)
        {
            var chosenPath = files[0].Path.LocalPath;
            await VerifyAndApplyRomAsync(chosenPath, "Starting ROM verification...", preservePreviousOnCancel: IsRomValid);
        }
    }

    private bool CanLaunchGame() => !IsGameRunning && !IsProcessing && IsRomValid && !string.IsNullOrEmpty(RomPath);

    [RelayCommand(CanExecute = nameof(CanLaunchGame))]
    public async Task LaunchGameAsync()
    {
        if (string.IsNullOrEmpty(RomPath) || !IsRomValid) return;
        if (IsGameRunning || (_activeProcess is { HasExited: false })) return;

        IsProcessing = true;
        ProgressValue = 50;
        ProgressText = "Launching game engine (nds_runner)...";

        try
        {
            var targetRomPath = RomPath;
            string? customRunnerPath = null;
            string? customSavePath = null;
            string? customSavestateDir = null;
            bool disableSkyHooks = false;
            var launchedCustomProfile = ActiveCustomProfile;
            if (launchedCustomProfile != null)
            {
                var (customOk, customErr) = await CustomAsmProfileService.ValidateCustomLaunchAsync(
                    targetRomPath, launchedCustomProfile);
                if (!string.Equals(RomPath, targetRomPath, StringComparison.Ordinal) ||
                    !ReferenceEquals(ActiveCustomProfile, launchedCustomProfile))
                {
                    StatusMessage = "Launch cancelled: ROM selection changed during pre-launch verification.";
                    ProgressText = "Launch Cancelled";
                    ProgressValue = 0;
                    return;
                }
                if (!customOk)
                {
                    StatusMessage = customErr;
                    ProgressText = "Launch Error";
                    ProgressValue = 0;
                    return;
                }
                customRunnerPath = launchedCustomProfile.RunnerPath;
                customSavePath = RomPreparationService.GetProfileSavePath(launchedCustomProfile.ProfileId);
                customSavestateDir = RomPreparationService.GetProfileSavestatesDir(launchedCustomProfile.ProfileId);
                disableSkyHooks = true;
            }

            var exported = Mods.TryRefreshMods(out var scanFailed, out var modExportError);
            var manifestPath = Mods.EnabledCount > 0
                ? RomPreparationService.GetActiveModsManifestPath()
                : null;
            if (scanFailed || (!exported && manifestPath != null))
            {
                StatusMessage = $"Failed to prepare active_mods.json: {modExportError}";
                ProgressText = "Launch Error";
                ProgressValue = 0;
                return;
            }
            var proc = RomPreparationService.LaunchGame(
                targetRomPath,
                line => LogsSaves.AppendLogLine(line),
                manifestPath,
                runnerPathOverride: customRunnerPath,
                savePathOverride: customSavePath,
                savestateDirOverride: customSavestateDir,
                disableSkyHooks: disableSkyHooks);
            _activeProcess = proc;
            IsGameRunning = true;
            int exitedHandled = 0;

            void HandleExit()
            {
                if (Interlocked.Exchange(ref exitedHandled, 1) != 0) return;
                var exitCode = 0;
                try { exitCode = proc.ExitCode; } catch { }
                void ApplyExitUi()
                {
                    if (ReferenceEquals(_activeProcess, proc))
                        _activeProcess = null;
                    IsGameRunning = false;
                    ProgressValue = exitCode == 0 ? 100 : 0;
                    ProgressText = exitCode == 0 ? "Ready to Play" : $"Engine Exited ({exitCode})";
                    StatusMessage = exitCode == 0
                        ? (launchedCustomProfile != null
                            ? $"Custom ASM Profile Active: {launchedCustomProfile.Name} [{launchedCustomProfile.Region}] (Fixed Hooks Disabled)"
                            : $"Verified Clean ROM: Pokémon Mystery Dungeon: Explorers of Sky [{RomRegion}]")
                        : $"nds_runner exited with code {exitCode}. Check Saves & Logs for details.";
                    LogsSaves.RefreshSaves();
                    RefreshEnvironmentSummary();
                }
                if (Application.Current != null)
                    Dispatcher.UIThread.Post(ApplyExitUi);
                else
                    ApplyExitUi();
            }

            proc.EnableRaisingEvents = true;
            proc.Exited += (_, _) => HandleExit();
            if (proc.HasExited)
                HandleExit();

            ProgressValue = 100;
            ProgressText = "Game Running";
            StatusMessage = launchedCustomProfile != null
                ? $"Custom ASM Profile '{launchedCustomProfile.Name}' is running (isolated save & hooks disabled)."
                : "SkyRecompiled is active. Enjoy your dungeon exploration!";
        }
        catch (Exception ex)
        {
            IsGameRunning = false;
            _activeProcess = null;
            StatusMessage = $"Failed to launch engine: {ex.Message}";
            ProgressText = "Launch Error";
        }
        finally
        {
            IsProcessing = false;
        }
    }

    private bool CanStopGame() => IsGameRunning && _activeProcess is { HasExited: false };

    [RelayCommand(CanExecute = nameof(CanStopGame))]
    public void StopGame()
    {
        var proc = _activeProcess;
        if (proc == null || proc.HasExited) return;

        try
        {
            proc.Kill(entireProcessTree: true);
            StatusMessage = "Stopped nds_runner process.";
        }
        catch (Exception ex)
        {
            StatusMessage = $"Unable to stop nds_runner: {ex.Message}";
        }
    }

    [RelayCommand]
    public void OpenSaveFolder()
    {
        try
        {
            RomPreparationService.OpenPathInOs(RomPreparationService.GetUserStorageDir(), createDirectory: true);
        }
        catch (Exception ex)
        {
            StatusMessage = $"Unable to open data folder: {ex.Message}";
        }
    }

    [RelayCommand]
    public void ResetRom()
    {
        if (IsGameRunning) return;
        _verifyCts?.Cancel();
        RomPreparationService.ClearSavedRomPath();
        ActiveCustomProfile = null;
        IsCustomRomPromptVisible = false;
        CustomProfileNameInput = "";
        RomPath = null;
        RomRegion = "None";
        RomSha1 = "";
        RomSizeText = "—";
        IsRomLoaded = false;
        IsRomValid = false;
        ProgressValue = 0;
        ProgressText = "Ready";
        StatusMessage = "Select your Explorers of Sky Nintendo DS ROM (.nds) to begin.";
        LogsSaves.SetActiveSaveContext(
            RomPreparationService.GetSavesDir(),
            RomPreparationService.GetSavestatesDir(),
            "Clean Profile");
        RefreshEnvironmentSummary();
    }
}
