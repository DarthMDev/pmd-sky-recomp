using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Security.Cryptography;
using System.Text.Json;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using SkyRecompiled.Launcher.Models;

namespace SkyRecompiled.Launcher.Services;

/// <summary>
/// Discovers, validates, registers, and builds isolated Custom ASM profiles
/// (e.g., SkyTemple ARM9 / overlay / overlay-36 hacks).
/// </summary>
public static class CustomAsmProfileService
{
    public const int ExpectedSchemaVersion = 1;

    private static readonly Regex ProfileIdPattern =
        new("^[a-z0-9][a-z0-9_-]{0,63}$", RegexOptions.Compiled | RegexOptions.CultureInvariant);

    private static readonly Regex LowerHexPattern =
        new("^[0-9a-f]+$", RegexOptions.Compiled | RegexOptions.CultureInvariant);

    public static bool IsValidProfileId(string? profileId)
        => !string.IsNullOrWhiteSpace(profileId) && ProfileIdPattern.IsMatch(profileId);

    public static bool IsValidHex(string? value, int expectedLength)
        => !string.IsNullOrEmpty(value)
           && value.Length == expectedLength
           && LowerHexPattern.IsMatch(value);

    public static string? NormalizeRegion(string? region)
    {
        if (string.IsNullOrWhiteSpace(region))
            return null;
        var upper = region.Trim().ToUpperInvariant();
        return upper switch
        {
            "NA" or "US" => "NA",
            "EU" => "EU",
            _ => null,
        };
    }

    public static bool TryLoadProfile(
        string profileJsonPath,
        out CustomAsmProfile? profile,
        out string? error)
    {
        profile = null;
        if (string.IsNullOrWhiteSpace(profileJsonPath) || !File.Exists(profileJsonPath))
        {
            error = "Custom ASM profile file does not exist.";
            return false;
        }

        try
        {
            var jsonText = File.ReadAllText(profileJsonPath);
            return TryParseProfileJson(jsonText, profileJsonPath, out profile, out error);
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException)
        {
            error = $"Unable to read custom profile: {ex.Message}";
            return false;
        }
    }

    public static bool TryParseProfileJson(
        string jsonText,
        string profileJsonPath,
        out CustomAsmProfile? profile,
        out string? error)
    {
        profile = null;
        try
        {
            using var doc = JsonDocument.Parse(jsonText);
            var root = doc.RootElement;
            if (root.ValueKind != JsonValueKind.Object)
            {
                error = "Profile JSON root must be an object.";
                return false;
            }

            if (!root.TryGetProperty("schema_version", out var schemaProp) ||
                schemaProp.ValueKind != JsonValueKind.Number ||
                !schemaProp.TryGetInt32(out var schemaVersion) ||
                schemaVersion != ExpectedSchemaVersion)
            {
                error = $"Unsupported custom profile schema_version (expected {ExpectedSchemaVersion}).";
                return false;
            }

            var profileId = TryGetString(root, "profile_id");
            if (!IsValidProfileId(profileId))
            {
                error = "Invalid custom profile_id (must match ^[a-z0-9][a-z0-9_-]{0,63}$).";
                return false;
            }

            var region = NormalizeRegion(TryGetString(root, "region"));
            if (region == null)
            {
                error = "Custom profile region must be NA or EU.";
                return false;
            }

            if (!root.TryGetProperty("is_custom_rom", out var customProp) ||
                customProp.ValueKind != JsonValueKind.True)
            {
                error = "Profile is_custom_rom must be true.";
                return false;
            }

            var romSha1 = TryGetString(root, "rom_sha1");
            if (!IsValidHex(romSha1, 40))
            {
                error = "Profile rom_sha1 must be a 40-character lowercase hex SHA-1.";
                return false;
            }

            var expectedProfileId = $"custom_{(region == "EU" ? "eu" : "us")}_{romSha1![..12]}";
            if (!string.Equals(profileId, expectedProfileId, StringComparison.Ordinal))
            {
                error = $"Custom profile_id '{profileId}' does not match expected '{expectedProfileId}'.";
                return false;
            }

            var execSha256 = TryGetString(root, "executable_sha256");
            if (!IsValidHex(execSha256, 64))
            {
                error = "Profile executable_sha256 must be a 64-character lowercase hex SHA-256.";
                return false;
            }

            var buildFingerprint = TryGetString(root, "build_fingerprint");
            if (!IsValidHex(buildFingerprint, 64))
            {
                error = "Profile build_fingerprint must be a 64-character lowercase hex SHA-256.";
                return false;
            }

            var hooksMode = TryGetString(root, "hooks_mode");
            if (!string.Equals(hooksMode, "disabled", StringComparison.Ordinal))
            {
                error = "Custom ASM profiles must enforce hooks_mode = \"disabled\".";
                return false;
            }

            var runnerPath = TryGetString(root, "runner_path");
            if (string.IsNullOrWhiteSpace(runnerPath) || !Path.IsPathRooted(runnerPath))
            {
                error = "Profile runner_path must be a non-empty absolute path.";
                return false;
            }

            var name = TryGetString(root, "name");
            if (string.IsNullOrWhiteSpace(name))
                name = profileId!;

            var romPath = TryGetString(root, "rom_path") ?? string.Empty;
            var builtUtc = TryGetString(root, "built_utc") ?? string.Empty;
            var hasOverlay36 = root.TryGetProperty("has_overlay36", out var ov36Prop) &&
                               ov36Prop.ValueKind == JsonValueKind.True;
            int bankCount = 0;
            if (root.TryGetProperty("bank_count", out var bcProp) && bcProp.ValueKind == JsonValueKind.Number)
                bcProp.TryGetInt32(out bankCount);

            var warnings = new List<string>();
            if (root.TryGetProperty("warnings", out var warnProp) && warnProp.ValueKind == JsonValueKind.Array)
            {
                foreach (var item in warnProp.EnumerateArray())
                {
                    if (item.ValueKind == JsonValueKind.String)
                    {
                        var text = item.GetString();
                        if (!string.IsNullOrWhiteSpace(text))
                            warnings.Add(text);
                    }
                }
            }

            profile = new CustomAsmProfile(
                ProfileId: profileId!,
                Name: name,
                RomPath: romPath,
                RomSha1: romSha1!,
                ExecutableSha256: execSha256!,
                BuildFingerprint: buildFingerprint!,
                Region: region,
                HooksMode: hooksMode!,
                HasOverlay36: hasOverlay36,
                BankCount: bankCount,
                RunnerPath: Path.GetFullPath(runnerPath),
                ProfileJsonPath: Path.GetFullPath(profileJsonPath),
                BuiltUtc: builtUtc,
                Warnings: warnings,
                IsRunnerAvailable: File.Exists(runnerPath));
            error = null;
            return true;
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException or JsonException or ArgumentException)
        {
            error = $"Unable to read custom profile: {ex.Message}";
            return false;
        }
    }

    public static IReadOnlyList<CustomAsmProfile> ListProfiles(
        string? profilesDir = null,
        string? baseDirOverride = null)
    {
        var results = new Dictionary<string, CustomAsmProfile>(StringComparer.Ordinal);
        var roots = new List<string>
        {
            profilesDir ?? RomPreparationService.GetProfilesDir(),
        };

        var appDir = string.IsNullOrWhiteSpace(baseDirOverride) ? AppContext.BaseDirectory : baseDirOverride;
        var parent = new DirectoryInfo(Path.GetFullPath(appDir));
        for (int depth = 0; depth < 8 && parent != null; depth++)
        {
            var candidate = Path.Combine(parent.FullName, "build", "profiles");
            if (Directory.Exists(candidate))
                roots.Add(candidate);
            parent = parent.Parent;
        }

        foreach (var root in roots)
        {
            if (string.IsNullOrWhiteSpace(root) || !Directory.Exists(root))
                continue;
            List<string> dirs;
            try
            {
                dirs = Directory.EnumerateDirectories(root).ToList();
            }
            catch
            {
                continue;
            }

            foreach (var dir in dirs.OrderBy(d => d, StringComparer.Ordinal))
            {
                var jsonPath = Path.Combine(dir, "profile.json");
                if (!File.Exists(jsonPath))
                    continue;
                if (TryLoadProfile(jsonPath, out var profile, out _) && profile != null)
                {
                    var candidateLaunchable = profile.IsRunnerAvailable && IsTrustedRunnerPath(profile.RunnerPath, baseDirOverride);
                    if (!results.TryGetValue(profile.ProfileId, out var existing))
                    {
                        results[profile.ProfileId] = profile;
                    }
                    else
                    {
                        var existingLaunchable = existing.IsRunnerAvailable && IsTrustedRunnerPath(existing.RunnerPath, baseDirOverride);
                        if (!existingLaunchable && candidateLaunchable)
                            results[profile.ProfileId] = profile;
                    }
                }
            }
        }

        return results.Values
            .OrderByDescending(p => p.IsRunnerAvailable && IsTrustedRunnerPath(p.RunnerPath, baseDirOverride))
            .ThenByDescending(p => p.IsRunnerAvailable)
            .ThenBy(p => p.Name, StringComparer.OrdinalIgnoreCase)
            .ToList();
    }

    public static CustomAsmProfile? FindProfileByRomSha1(
        string romSha1,
        string? profilesDir = null,
        string? baseDirOverride = null,
        string? preferredRegion = null)
    {
        if (!IsValidHex(romSha1?.ToLowerInvariant(), 40))
            return null;

        var normalizedRegion = NormalizeRegion(preferredRegion);
        var normalizedSha = romSha1!.ToLowerInvariant();
        return ListProfiles(profilesDir, baseDirOverride)
            .FirstOrDefault(p =>
                string.Equals(p.RomSha1, normalizedSha, StringComparison.Ordinal) &&
                (normalizedRegion == null || string.Equals(p.Region, normalizedRegion, StringComparison.Ordinal)));
    }

    private static string ResolveRealPath(string path)
    {
        var full = Path.GetFullPath(path);
        var segments = new Stack<string>();
        var cursor = full;
        while (!string.IsNullOrEmpty(cursor))
        {
            var parent = Path.GetDirectoryName(cursor);
            if (string.IsNullOrEmpty(parent) || parent == cursor)
            {
                segments.Push(cursor);
                break;
            }
            if (Directory.Exists(cursor))
            {
                var linkTarget = new DirectoryInfo(cursor).ResolveLinkTarget(returnFinalTarget: true);
                if (linkTarget != null)
                {
                    cursor = Path.GetFullPath(linkTarget.FullName);
                    continue;
                }
            }
            else if (File.Exists(cursor))
            {
                var linkTarget = new FileInfo(cursor).ResolveLinkTarget(returnFinalTarget: true);
                if (linkTarget != null)
                {
                    cursor = Path.GetFullPath(linkTarget.FullName);
                    continue;
                }
            }
            segments.Push(Path.GetFileName(cursor));
            cursor = parent;
        }

        var resolved = segments.Pop();
        while (segments.Count > 0)
            resolved = Path.Combine(resolved, segments.Pop());
        return Path.GetFullPath(resolved);
    }

    public static bool IsTrustedRunnerPath(string runnerPath, string? baseDirOverride = null)
    {
        if (string.IsNullOrWhiteSpace(runnerPath) || !Path.IsPathRooted(runnerPath))
            return false;

        string fullRunner;
        try
        {
            fullRunner = ResolveRealPath(runnerPath);
        }
        catch
        {
            return false;
        }

        var comparison = OperatingSystem.IsWindows() ? StringComparison.OrdinalIgnoreCase : StringComparison.Ordinal;
        static bool IsUnderDirectory(string candidatePath, string dirPath, StringComparison cmp)
        {
            var normalizedDir = ResolveRealPath(dirPath).TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar)
                                + Path.DirectorySeparatorChar;
            return candidatePath.StartsWith(normalizedDir, cmp);
        }

        var appDir = string.IsNullOrWhiteSpace(baseDirOverride) ? AppContext.BaseDirectory : baseDirOverride;
        if (Directory.Exists(appDir) && IsUnderDirectory(fullRunner, appDir, comparison))
            return true;

        var current = new DirectoryInfo(Path.GetFullPath(appDir));
        for (int depth = 0; depth < 9 && current != null; depth++)
        {
            var buildDir = Path.Combine(current.FullName, "build");
            if (Directory.Exists(buildDir) && IsUnderDirectory(fullRunner, buildDir, comparison))
            {
                var resolvedBuild = ResolveRealPath(buildDir);
                var rel = Path.GetRelativePath(resolvedBuild, fullRunner);
                var firstSegment = rel.Split(new[] { Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar }, 2)[0];
                if (firstSegment.Equals("runner", comparison) || firstSegment.StartsWith("runner-", comparison))
                    return true;
            }
            current = current.Parent;
        }

        return false;
    }

    public static CustomAsmProfile RegisterProfile(string sourceProfileJsonPath, string? profilesDir = null)
    {
        if (string.IsNullOrWhiteSpace(sourceProfileJsonPath) || !File.Exists(sourceProfileJsonPath))
            throw new FileNotFoundException("Custom ASM profile file does not exist.", sourceProfileJsonPath);

        var content = File.ReadAllText(sourceProfileJsonPath);
        return RegisterProfileFromContent(content, sourceProfileJsonPath, profilesDir);
    }

    public static CustomAsmProfile RegisterProfileFromContent(
        string content,
        string sourceProfileJsonPath,
        string? profilesDir = null)
    {
        if (!TryParseProfileJson(content, sourceProfileJsonPath, out var parsed, out var err) || parsed == null)
            throw new InvalidDataException(err ?? "Invalid custom ASM profile JSON.");

        var targetRoot = profilesDir ?? RomPreparationService.GetProfilesDir();
        var destDir = Path.Combine(targetRoot, parsed.ProfileId);
        Directory.CreateDirectory(destDir);
        var destPath = Path.Combine(destDir, "profile.json");

        var tmpPath = Path.Combine(destDir, $".profile.{Guid.NewGuid():N}.tmp");
        try
        {
            File.WriteAllText(tmpPath, content);
            File.Move(tmpPath, destPath, overwrite: true);
        }
        finally
        {
            if (File.Exists(tmpPath))
                File.Delete(tmpPath);
        }

        if (!TryParseProfileJson(content, destPath, out var registered, out var loadErr) || registered == null)
            throw new InvalidDataException(loadErr ?? "Failed to reload registered custom profile.");
        return registered;
    }

    public static bool TryLocateBuildScript(out string? buildScriptPath, string? baseDirOverride = null)
    {
        var appDir = string.IsNullOrWhiteSpace(baseDirOverride) ? AppContext.BaseDirectory : baseDirOverride;
        var current = new DirectoryInfo(Path.GetFullPath(appDir));
        for (int depth = 0; depth < 9 && current != null; depth++)
        {
            var candidate = Path.Combine(current.FullName, "scripts", "build.py");
            if (File.Exists(candidate))
            {
                buildScriptPath = candidate;
                return true;
            }
            current = current.Parent;
        }
        buildScriptPath = null;
        return false;
    }

    public static async Task<(bool Ok, string Error)> ValidateCustomLaunchAsync(
        string romPath,
        CustomAsmProfile profile,
        CancellationToken ct = default,
        string? baseDirOverride = null)
    {
        if (string.IsNullOrWhiteSpace(romPath) || !File.Exists(romPath))
            return (false, "Selected custom ROM file no longer exists on disk.");

        if (!IsValidProfileId(profile.ProfileId))
            return (false, "Invalid custom ASM profile identifier.");

        if (!File.Exists(profile.RunnerPath))
            return (false, $"Custom ASM runner executable is missing at '{profile.RunnerPath}'. Rebuild the custom profile before launching.");

        if (!IsTrustedRunnerPath(profile.RunnerPath, baseDirOverride))
            return (false, $"Refusing to launch untrusted runner_path outside SkyRecompiled build/app directories: '{profile.RunnerPath}'.");

        if (!string.Equals(profile.HooksMode, "disabled", StringComparison.Ordinal))
            return (false, "Refusing to launch custom ASM profile without hooks_mode = \"disabled\".");

        var info = await RomPreparationService.VerifyRomAsync(romPath, ct: ct);
        if (!string.Equals(info.Sha1, profile.RomSha1, StringComparison.OrdinalIgnoreCase))
        {
            return (false, $"Custom ROM SHA-1 mismatch (file changed on disk to {info.Sha1}, profile expects {profile.RomSha1}). Rebuild the custom ASM profile.");
        }

        return (true, string.Empty);
    }

    public static async Task<CustomAsmBuildResult> BuildCustomProfileAsync(
        string romPath,
        string region,
        string? profileName = null,
        Action<string>? onLogLine = null,
        string? profilesDir = null,
        string? baseDirOverride = null,
        CancellationToken ct = default)
    {
        var normalizedRegion = NormalizeRegion(region);
        if (normalizedRegion == null)
            return new CustomAsmBuildResult(false, null, "Region must be NA or EU.");

        if (string.IsNullOrWhiteSpace(romPath) || !File.Exists(romPath))
            return new CustomAsmBuildResult(false, null, "Selected ROM file does not exist.");

        if (!TryLocateBuildScript(out var buildScript, baseDirOverride) || buildScript == null)
        {
            return new CustomAsmBuildResult(
                false,
                null,
                "Source build orchestrator (scripts/build.py) was not found. Use CLI build or import a prebuilt profile.json.");
        }

        var romInfo = await RomPreparationService.VerifyRomAsync(romPath, ct: ct);
        if (string.IsNullOrEmpty(romInfo.Sha1))
            return new CustomAsmBuildResult(false, null, "Unable to hash the selected ROM file.");

        var targetProfilesDir = profilesDir ?? RomPreparationService.GetProfilesDir();
        Directory.CreateDirectory(targetProfilesDir);

        var pythonExe = LocatePythonExecutable();
        if (pythonExe == null)
            return new CustomAsmBuildResult(false, null, "Python 3 executable was not found on PATH.");

        var repoRoot = Path.GetDirectoryName(Path.GetDirectoryName(buildScript)!)!;
        string? windowsSdl3Sdk = null;
        if (OperatingSystem.IsWindows())
        {
            windowsSdl3Sdk = LocateWindowsSdl3Sdk(repoRoot);
            if (windowsSdl3Sdk == null)
            {
                return new CustomAsmBuildResult(
                    false,
                    null,
                    "Windows Custom ASM builds require the SDL3 MinGW SDK. Set SKY_SDL3_SDK or build via CLI with --sdl3-sdk <path>.");
            }
        }

        var expectedProfileId = $"custom_{(normalizedRegion == "EU" ? "eu" : "us")}_{romInfo.Sha1[..12]}";
        var builtProfilePath = Path.Combine(targetProfilesDir, expectedProfileId, "profile.json");
        var invocationProfilePath = Path.Combine(Path.GetTempPath(), $"skyrecompiled-profile-{Guid.NewGuid():N}.json");

        var psi = new ProcessStartInfo
        {
            FileName = pythonExe,
            UseShellExecute = false,
            WorkingDirectory = repoRoot,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
        };
        psi.ArgumentList.Add(buildScript);
        psi.ArgumentList.Add("--rom");
        psi.ArgumentList.Add(romPath);
        psi.ArgumentList.Add("--allow-custom-rom");
        psi.ArgumentList.Add("--region");
        psi.ArgumentList.Add(normalizedRegion);
        psi.ArgumentList.Add("--profiles-dir");
        psi.ArgumentList.Add(targetProfilesDir);
        psi.ArgumentList.Add("--expected-rom-sha1");
        psi.ArgumentList.Add(romInfo.Sha1);
        psi.ArgumentList.Add("--profile-out");
        psi.ArgumentList.Add(invocationProfilePath);
        if (windowsSdl3Sdk != null)
        {
            psi.ArgumentList.Add("--sdl3-sdk");
            psi.ArgumentList.Add(windowsSdl3Sdk);
        }
        if (!string.IsNullOrWhiteSpace(profileName))
        {
            psi.ArgumentList.Add("--custom-profile-name");
            psi.ArgumentList.Add(profileName.Trim());
        }

        try
        {
            using var proc = Process.Start(psi);
            if (proc == null)
                return new CustomAsmBuildResult(false, null, "Failed to start scripts/build.py process.");

            using var reg = ct.Register(() =>
            {
                try
                {
                    if (!proc.HasExited)
                        proc.Kill(entireProcessTree: true);
                }
                catch
                {
                    // Ignore kill races
                }
            });

            proc.OutputDataReceived += (_, e) => { if (e.Data != null) onLogLine?.Invoke(e.Data); };
            proc.ErrorDataReceived += (_, e) => { if (e.Data != null) onLogLine?.Invoke(e.Data); };
            proc.BeginOutputReadLine();
            proc.BeginErrorReadLine();

            await proc.WaitForExitAsync(ct);
            if (proc.ExitCode != 0)
            {
                return new CustomAsmBuildResult(
                    false,
                    null,
                    $"Custom ASM build failed with exit code {proc.ExitCode}. Inspect Saves & Logs for compiler/validator output.");
            }

            if (!TryLoadProfile(invocationProfilePath, out var loaded, out _) ||
                loaded == null ||
                !loaded.IsRunnerAvailable ||
                !IsTrustedRunnerPath(loaded.RunnerPath, baseDirOverride) ||
                !loaded.ProfileId.Equals(expectedProfileId, StringComparison.OrdinalIgnoreCase) ||
                !loaded.RomSha1.Equals(romInfo.Sha1, StringComparison.OrdinalIgnoreCase) ||
                !loaded.Region.Equals(normalizedRegion, StringComparison.OrdinalIgnoreCase))
            {
                return new CustomAsmBuildResult(
                    false,
                    null,
                    "Custom ASM build finished, but the resulting profile.json or runner binary could not be verified.");
            }

            if (!File.Exists(builtProfilePath) ||
                !TryLoadProfile(builtProfilePath, out var persistentLoaded, out _) ||
                persistentLoaded == null ||
                !persistentLoaded.IsRunnerAvailable ||
                !IsTrustedRunnerPath(persistentLoaded.RunnerPath, baseDirOverride) ||
                !persistentLoaded.ProfileId.Equals(expectedProfileId, StringComparison.OrdinalIgnoreCase) ||
                !persistentLoaded.RomSha1.Equals(romInfo.Sha1, StringComparison.OrdinalIgnoreCase) ||
                !persistentLoaded.Region.Equals(normalizedRegion, StringComparison.OrdinalIgnoreCase))
            {
                return new CustomAsmBuildResult(
                    false,
                    null,
                    "Custom ASM build finished, but the persistent registered profile.json could not be confirmed.");
            }

            return new CustomAsmBuildResult(true, persistentLoaded, $"Built custom ASM profile '{persistentLoaded.Name}'.");
        }
        finally
        {
            try
            {
                if (File.Exists(invocationProfilePath))
                    File.Delete(invocationProfilePath);
            }
            catch
            {
                // Ignore temp cleanup failure
            }
        }
    }

    private static string? LocateWindowsSdl3Sdk(string repoRoot)
    {
        static bool IsValidSdk(string? dir)
        {
            if (string.IsNullOrWhiteSpace(dir) || !Directory.Exists(dir))
                return false;
            return File.Exists(Path.Combine(dir, "cmake", "SDL3Config.cmake")) &&
                   File.Exists(Path.Combine(dir, "x86_64-w64-mingw32", "bin", "SDL3.dll"));
        }

        var envSdk = Environment.GetEnvironmentVariable("SKY_SDL3_SDK");
        if (IsValidSdk(envSdk))
            return Path.GetFullPath(envSdk!);

        var envSdl3Dir = Environment.GetEnvironmentVariable("SDL3_DIR");
        if (!string.IsNullOrWhiteSpace(envSdl3Dir))
        {
            var parent = Path.GetDirectoryName(envSdl3Dir.TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar));
            if (IsValidSdk(parent))
                return Path.GetFullPath(parent!);
        }

        foreach (var parentName in new[] { "build", "third_party" })
        {
            var parentDir = Path.Combine(repoRoot, parentName);
            if (!Directory.Exists(parentDir))
                continue;
            foreach (var sub in Directory.EnumerateDirectories(parentDir, "SDL3*"))
            {
                if (IsValidSdk(sub))
                    return Path.GetFullPath(sub);
            }
        }
        return null;
    }

    public static string FormatProfileSummary(CustomAsmProfile profile)
    {
        var fpShort = profile.BuildFingerprint.Length >= 12 ? profile.BuildFingerprint[..12] : profile.BuildFingerprint;
        var ov36 = profile.HasOverlay36 ? "Yes" : "No";
        var savePath = RomPreparationService.GetProfileSavePath(profile.ProfileId);
        return
            $"Profile ID: {profile.ProfileId} • Region: {profile.Region} • Banks: {profile.BankCount}\n" +
            $"Overlay 36: {ov36} • Fixed Hooks: Disabled ({profile.HooksMode}) • Fingerprint: {fpShort}...\n" +
            $"Isolated Save: {savePath}";
    }

    private static string? TryGetString(JsonElement obj, string propertyName)
        => obj.TryGetProperty(propertyName, out var prop) && prop.ValueKind == JsonValueKind.String
            ? prop.GetString()
            : null;

    private static string? LocatePythonExecutable()
    {
        var candidates = OperatingSystem.IsWindows()
            ? new[] { "python", "python3" }
            : new[] { "python3", "python" };
        var pathEnv = Environment.GetEnvironmentVariable("PATH") ?? string.Empty;
        var dirs = pathEnv.Split(Path.PathSeparator, StringSplitOptions.RemoveEmptyEntries);
        foreach (var cmd in candidates)
        {
            var exe = OperatingSystem.IsWindows() && !cmd.EndsWith(".exe", StringComparison.OrdinalIgnoreCase)
                ? $"{cmd}.exe"
                : cmd;
            foreach (var dir in dirs)
            {
                var full = Path.Combine(dir, exe);
                if (File.Exists(full))
                    return full;
            }
        }
        return null;
    }
}
