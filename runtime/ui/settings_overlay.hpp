#pragma once

#include "../camera/dungeon_camera.hpp"
#include "../camera/subpixel_interpolator.hpp"
#include "../gpu2d/widescreen_ppu.hpp"
#include "../rescue/online_rescue_service.hpp"
#include "../shaders/weather_shader_pipeline.hpp"

extern "C" {
#include "recomp_runtime_ui.h"
}

#include <array>
#include <cstddef>
#include <cstdint>
#include <filesystem>
#include <functional>
#include <optional>
#include <span>
#include <string>
#include <string_view>
#include <vector>

namespace skyrecomp::ui {

/// Controller button preset for PMD: Explorers of Sky (Task 3.4).
enum class ControllerRemapPreset : uint8_t {
    StandardNintendoDs = 0, // Default DS button layout
    ModernDungeon = 1,      // L/Y swapped for dungeon diagonals / move shortcut
    SwappedConfirmCancel = 2, // A/B swapped for confirm/cancel preference
    Custom = 3,             // Individual controller bindings edited by the user
};

/// Resolved DS keypad bitmask remap table for a controller preset.
struct DsButtonMapping {
    uint16_t confirm_bit = (1u << 0);    // KEY_A
    uint16_t cancel_bit = (1u << 1);     // KEY_B
    uint16_t menu_bit = (1u << 10);      // KEY_X
    uint16_t sort_bit = (1u << 11);      // KEY_Y
    uint16_t shoulder_l_bit = (1u << 9); // KEY_L
    uint16_t shoulder_r_bit = (1u << 8); // KEY_R
};

/// Binding slots shared by the controller and keyboard remap pages.
/// Order: Up, Down, Left, Right, A, B, X, Y, L, R, Start, Select.
inline constexpr size_t kBindingCount = 12;
using BindingArray = std::array<int, kBindingCount>;

/// Default gamepad codes are SDL controller-button enum values + 1.
inline constexpr BindingArray kDefaultControllerBindings = {
    12, 13, 14, 15, 1, 2, 3, 4, 10, 11, 7, 5};
/// Default keyboard codes are SDL scancodes.
inline constexpr BindingArray kDefaultKeyboardBindings = {
    82, 81, 80, 79, 29, 27, 22, 4, 20, 26, 40, 42};

/// Complete user-configurable settings state managed by the in-game `recomp-ui` overlay.
struct SkySettingsState {
    gpu2d::AspectRatioPreset aspect_ratio = gpu2d::AspectRatioPreset::Widescreen_16_9;
    gpu2d::HudLayoutMode hud_layout = gpu2d::HudLayoutMode::DualScreenAnchored;
    camera::RefreshRateMode refresh_rate = camera::RefreshRateMode::ProMotion_120Hz;
    shaders::ShaderFilterPreset shader_filter = shaders::ShaderFilterPreset::Nearest;
    bool weather_ambient_bloom = true;
    bool show_fps_meter = false;
    int audio_volume_percent = 100; // 0 .. 100 (step 10)
    bool audio_muted = false;
    ControllerRemapPreset controller_preset = ControllerRemapPreset::StandardNintendoDs;
    BindingArray controller_bindings = kDefaultControllerBindings;
    BindingArray keyboard_bindings = kDefaultKeyboardBindings;
    bool rescue_online_enabled = true;
    bool rescue_auto_sync = true;
    std::string rescue_endpoint = rescue::kDefaultRescueEndpoint;
};

/// Host input snapshot for driving the overlay toggle (`F1` / `F2` / `Guide` / `Select+Start`) and navigation.
struct OverlayInputState {
    bool f1_pressed = false;
    bool f2_pressed = false;
    bool gamepad_guide_pressed = false;
    bool gamepad_select_held = false;
    bool gamepad_start_held = false;
    std::optional<RecompRuntimeUiInput> nav_input = std::nullopt;
};

/// Menu item indices inside the SkyRecompiled settings overlay.
enum class SettingsItemIndex : size_t {
    AspectRatio = 0,
    HudLayout = 1,
    FrameInterpolation = 2,
    ShaderFilter = 3,
    WeatherBloom = 4,
    AudioVolume = 5,
    FpsMeter = 6,
    ControllerMapping = 7,
    Count = 8,
};

/// Live runtime consumers bound to `SkySettingsOverlay` so changes made in the overlay or loaded
/// from disk automatically propagate to graphics subsystems, audio output, input remapping, and disk.
struct RuntimeConsumerBindings {
    gpu2d::WidescreenPpu* ppu = nullptr;
    camera::DungeonCameraHook* camera_hook = nullptr;
    camera::SubpixelInterpolator* interpolator = nullptr;
    shaders::WeatherShaderPipeline* shader_pipeline = nullptr;
    std::function<void(int effective_volume_percent, bool muted)> on_audio_settings_changed{};
    std::function<void(const DsButtonMapping& mapping)> on_controller_mapping_changed{};
    std::function<void(const BindingArray&)> on_controller_bindings_changed{};
    std::function<void(const BindingArray&)> on_keyboard_bindings_changed{};
    rescue::OnlineRescueService* rescue_service = nullptr;
    pmdsky::Region region = pmdsky::Region::NA;
    std::function<std::pair<uint8_t*, size_t>()> get_writable_main_ram{};
    std::function<void(std::string_view)> on_copy_clipboard{};
    std::function<std::string()> get_clipboard_text{};
    std::function<void(bool online_enabled, bool auto_sync, const std::string& endpoint)>
        on_rescue_settings_changed{};
    std::filesystem::path config_file_path{};
};

/// Interactive In-Game Settings Overlay powered by `third_party/recomp-ui` (Task 3.4).
class SkySettingsOverlay {
public:
    /// Constructs the in-game settings overlay with the given initial state.
    explicit SkySettingsOverlay(const SkySettingsState& initial_state = {}) noexcept;

    /// Destroys the underlying `RecompRuntimeUi` instance.
    ~SkySettingsOverlay() noexcept;

    SkySettingsOverlay(const SkySettingsOverlay&) = delete;
    SkySettingsOverlay& operator=(const SkySettingsOverlay&) = delete;

    /// Returns true if the underlying `RecompRuntimeUi` context was initialized.
    [[nodiscard]] bool IsValid() const noexcept { return ui_ != nullptr; }

    /// Returns the owned `recomp-ui` context for host frontends that already drive input/rendering.
    [[nodiscard]] RecompRuntimeUi* Handle() const noexcept { return ui_; }

    /// Returns true when the settings overlay menu is currently open on screen.
    [[nodiscard]] bool IsVisible() const noexcept;

    /// Opens or closes the settings overlay menu.
    void SetVisible(bool visible) noexcept;

    /// Returns the current settings state.
    [[nodiscard]] const SkySettingsState& GetState() const noexcept { return state_; }

    /// Updates the settings state and immediately synchronizes any bound runtime consumers.
    void SetState(const SkySettingsState& state) noexcept;

    /// Returns the index of the currently highlighted row in the settings overlay.
    [[nodiscard]] size_t GetSelectedIndex() const noexcept;

    /// True while a controller or keyboard binding row is waiting for input.
    [[nodiscard]] bool IsCapturingBinding() const noexcept {
        return capture_binding_slot_ >= 0;
    }
    [[nodiscard]] bool IsCapturingControllerBinding() const noexcept {
        return IsCapturingBinding() && capture_controller_binding_;
    }

    /// Completes or cancels a pending binding capture. Return true if consumed.
    bool CaptureKeyboardBinding(int scancode) noexcept;
    bool CaptureControllerBinding(int binding_code) noexcept;

    /// Binds live graphics subsystems, audio/controller callbacks, and an optional config file path,
    /// immediately applying the current settings state to all bound consumers.
    void BindRuntimeConsumers(RuntimeConsumerBindings bindings) noexcept;

    /// Processes host keyboard (`F1`) and gamepad (`Guide` or `Select+Start`) toggle inputs
    /// plus `recomp-ui` navigation/adjustment actions.
    /// Returns true if the overlay is currently visible (meaning game input should be paused/consumed).
    bool HandleInput(const OverlayInputState& input) noexcept;

    /// Synchronizes the current `SkySettingsState` into live Milestone 3 runtime subsystems.
    void ApplyToSubsystems(
        gpu2d::WidescreenPpu& ppu,
        camera::DungeonCameraHook& camera_hook,
        camera::SubpixelInterpolator& interpolator,
        shaders::WeatherShaderPipeline& shader_pipeline) const noexcept;

    /// Returns the effective output volume percentage in [0, 100] (0 when muted).
    [[nodiscard]] int GetEffectiveAudioVolumePercent() const noexcept {
        return state_.audio_muted ? 0 : state_.audio_volume_percent;
    }

    /// Scales a buffer of signed 16-bit PCM audio samples in-place using the active volume and mute state.
    void ScaleAudioSamplesInt16(std::span<int16_t> pcm_samples) const noexcept;

    /// Resolves the DS keypad bitmask mapping for the active controller preset.
    [[nodiscard]] DsButtonMapping GetActiveButtonMapping() const noexcept;

    /// Remaps a logical DS pressed-button bitmask (where bit 0=A, 1=B, 8=R, 9=L, 10=X, 11=Y)
    /// into the effective hardware keypad mask according to `GetActiveButtonMapping()`.
    [[nodiscard]] uint16_t RemapDsKeyinputMask(uint16_t logical_pressed_mask) const noexcept;

    /// Renders the `recomp-ui` settings overlay onto `framebuffer_argb` (`width * height` ARGB8888).
    bool RenderArgb8888(std::span<uint32_t> framebuffer_argb, int width, int height) noexcept;

    /// Opens the overlay directly on the "Online Rescue" section (`F2`).
    void OpenOnlineRescueSection() noexcept;

    /// Refreshes live Online Rescue row labels, enabled states, and descriptions from `bindings_.rescue_service`.
    void RefreshRescueUi() noexcept;

    /// Displays an in-game toast notification for `duration_ms` milliseconds.
    void ShowToast(std::string_view title,
                   std::string_view body,
                   uint64_t now_ms,
                   uint64_t duration_ms = 5000) noexcept;

    /// Expires active timed toasts once `now_ms` passes the deadline.
    void UpdateToast(uint64_t now_ms) noexcept;

    /// Serializes `SkySettingsState` to a human-readable TOML string.
    [[nodiscard]] std::string SerializeToToml() const;

    /// Parses `SkySettingsState` from a TOML string and applies the loaded settings to bound consumers.
    bool LoadFromToml(std::string_view toml_text) noexcept;

    /// Saves the current `SkySettingsState` as TOML to the specified file path.
    bool SaveToFile(const std::filesystem::path& path) const noexcept;

    /// Loads `SkySettingsState` from a TOML file on disk and applies it to all bound consumers.
    bool LoadFromFile(const std::filesystem::path& path) noexcept;

private:
    /// Synchronizes current graphics, audio, and controller settings to all bound consumers.
    void NotifyBoundConsumers() noexcept;

    /// `recomp-ui` callback that reads the current integer value for a menu item.
    static int CallbackGetValue(void* context, const RecompRuntimeUiItem* item, int* value_out) noexcept;
    /// `recomp-ui` callback that updates the integer value for a menu item.
    static int CallbackSetValue(void* context, const RecompRuntimeUiItem* item, int value) noexcept;
    /// `recomp-ui` callback that executes a button action item (e.g., Resume Game).
    static int CallbackRunAction(void* context, const RecompRuntimeUiItem* item) noexcept;
    /// `recomp-ui` callback that reports whether a menu item is currently enabled.
    static int CallbackIsEnabled(void* context, const RecompRuntimeUiItem* item) noexcept;
    /// `recomp-ui` callback invoked after any value change to persist settings to disk.
    static void CallbackSave(void* context) noexcept;
    void RefreshBindingLabels() noexcept;
    void RefreshControllerPresetDescription() noexcept;
    void FinishBindingCapture(int value, bool cancel) noexcept;

    SkySettingsState state_{};
    RuntimeConsumerBindings bindings_{};
    std::vector<RecompRuntimeUiItem> menu_items_{};
    std::array<std::string, kBindingCount * 2> binding_labels_{};
    std::string controller_preset_description_{};
    std::string pending_claim_uuid_{};
    rescue::RescueUiSnapshot cached_rescue_snapshot_{};
    std::array<char, 96> rescue_status_label_{};
    std::array<char, 160> rescue_status_desc_{};
    std::array<char, 160> rescue_endpoint_desc_{};
    std::array<char, 96> rescue_board_refresh_label_{};
    std::array<char, 160> rescue_board_refresh_desc_{};
    std::array<std::array<char, 96>, rescue::kMaxBoardEntries> rescue_board_labels_{};
    std::array<std::array<char, 160>, rescue::kMaxBoardEntries> rescue_board_descs_{};
    RecompRuntimeUi* ui_ = nullptr;
    int capture_binding_slot_ = -1;
    bool capture_controller_binding_ = false;
    bool prev_chord_held_ = false;
    uint64_t toast_expires_ms_ = 0;
};

} // namespace skyrecomp::ui
