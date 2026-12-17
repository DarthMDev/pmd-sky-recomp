set(SKY_RUNNER_OUTPUT_DIR "${CMAKE_CURRENT_BINARY_DIR}" CACHE PATH
    "Directory for the SkyRecompiled runner executable")

if(NOT DEFINED NDS_RECOMP_UI_ROOT AND NOT DEFINED ENV{RECOMP_UI_ROOT})
    set(NDS_RECOMP_UI_ROOT "${PROJECT_SOURCE_DIR}/third_party/recomp-ui" CACHE PATH
        "Path to the pinned recomp-ui checkout")
endif()

find_package(Threads REQUIRED)

add_library(sky_runtime_enhancements STATIC
    "${CMAKE_CURRENT_LIST_DIR}/gpu2d/widescreen_ppu.cpp"
    "${CMAKE_CURRENT_LIST_DIR}/camera/dungeon_camera.cpp"
    "${CMAKE_CURRENT_LIST_DIR}/camera/dungeon_entities.cpp"
    "${CMAKE_CURRENT_LIST_DIR}/camera/subpixel_interpolator.cpp"
    "${CMAKE_CURRENT_LIST_DIR}/shaders/weather_shader_pipeline.cpp"
    "${CMAKE_CURRENT_LIST_DIR}/ui/settings_overlay.cpp"
    "${CMAKE_CURRENT_LIST_DIR}/ui/remaster_hud.cpp"
    "${CMAKE_CURRENT_LIST_DIR}/ui/guest_ui_state.cpp"
    "${CMAKE_CURRENT_LIST_DIR}/nitrofs/nitrofs_mod_loader.cpp"
    "${CMAKE_CURRENT_LIST_DIR}/rescue/rescue_mail_codec.cpp"
    "${CMAKE_CURRENT_LIST_DIR}/rescue/guest_rescue_bridge.cpp"
    "${CMAKE_CURRENT_LIST_DIR}/rescue/rescue_http_client.cpp"
    "${CMAKE_CURRENT_LIST_DIR}/rescue/online_rescue_service.cpp"
    "${NDS_RECOMP_UI_ROOT}/src/common/recomp_runtime_ui.c"
)
target_compile_features(sky_runtime_enhancements PUBLIC cxx_std_20)
target_link_libraries(sky_runtime_enhancements PUBLIC Threads::Threads)
if(APPLE)
    target_sources(sky_runtime_enhancements PRIVATE
        "${CMAKE_CURRENT_LIST_DIR}/rescue/rescue_http_client_apple.mm"
    )
    set_source_files_properties(
        "${CMAKE_CURRENT_LIST_DIR}/rescue/rescue_http_client_apple.mm"
        PROPERTIES COMPILE_OPTIONS "-fobjc-arc"
    )
    set_target_properties(sky_runtime_enhancements PROPERTIES
        OBJCXX_STANDARD 20
        OBJCXX_STANDARD_REQUIRED ON
    )
    target_link_libraries(sky_runtime_enhancements PUBLIC "-framework Foundation")
elseif(WIN32)
    target_link_libraries(sky_runtime_enhancements PUBLIC winhttp)
elseif(UNIX)
    find_package(CURL QUIET)
    if(CURL_FOUND)
        target_link_libraries(sky_runtime_enhancements PUBLIC CURL::libcurl)
        target_compile_definitions(sky_runtime_enhancements PUBLIC SKY_HAVE_LIBCURL=1)
    endif()
endif()
target_include_directories(sky_runtime_enhancements PUBLIC
    "${PROJECT_SOURCE_DIR}/include"
    "${CMAKE_CURRENT_LIST_DIR}"
    "${NDS_RECOMP_UI_ROOT}/src"
)

if(DEFINED NDS_GENERATED_DIR)
    set(_sky_gen_dir "${NDS_GENERATED_DIR}")
else()
    set(_sky_gen_dir "${CMAKE_CURRENT_LIST_DIR}/../third_party/ndsrecomp/generated")
endif()

if(EXISTS "${_sky_gen_dir}/arm9_bios.c")
    if((NOT DEFINED NDS_BUILD_PROFILE OR NDS_BUILD_PROFILE STREQUAL "") AND
       CMAKE_BUILD_TYPE MATCHES "^(Release|RelWithDebInfo|MinSizeRel)$")
        set(NDS_BUILD_PROFILE "release" CACHE STRING "Engine build profile" FORCE)
    endif()
    add_subdirectory("${CMAKE_CURRENT_LIST_DIR}/../third_party/ndsrecomp/runner" ndsrecomp)
    target_link_libraries(nds_runner PRIVATE sky_runtime_enhancements)
    if(APPLE AND NDS_SDL_BACKEND STREQUAL "SDL3")
        include(shaders/metal_hd_presenter.cmake)
    endif()
    set_target_properties(nds_runner PROPERTIES
        RUNTIME_OUTPUT_DIRECTORY "${SKY_RUNNER_OUTPUT_DIR}"
        RUNTIME_OUTPUT_DIRECTORY_RELEASE "${SKY_RUNNER_OUTPUT_DIR}")
    if(UNIX AND NOT APPLE)
        set_target_properties(nds_runner PROPERTIES
            BUILD_WITH_INSTALL_RPATH TRUE
            INSTALL_RPATH "$ORIGIN")
    endif()
else()
    message(STATUS "Skipping nds_runner because ${_sky_gen_dir}/arm9_bios.c is missing")
endif()

add_executable(pmdsky_bindings_test "${PROJECT_SOURCE_DIR}/tests/pmdsky_bindings_test.cpp")
target_link_libraries(pmdsky_bindings_test PRIVATE sky_runtime_enhancements)
if(MSVC)
    target_compile_options(pmdsky_bindings_test PRIVATE /UNDEBUG)
else()
    target_compile_options(pmdsky_bindings_test PRIVATE -UNDEBUG)
endif()
add_test(NAME pmdsky_bindings_test COMMAND pmdsky_bindings_test)

add_executable(milestone3_runtime_test "${PROJECT_SOURCE_DIR}/tests/milestone3_runtime_test.cpp")
target_link_libraries(milestone3_runtime_test PRIVATE sky_runtime_enhancements)
if(MSVC)
    target_compile_options(milestone3_runtime_test PRIVATE /UNDEBUG)
else()
    target_compile_options(milestone3_runtime_test PRIVATE -UNDEBUG)
endif()
add_test(NAME milestone3_runtime_test COMMAND milestone3_runtime_test)

add_executable(nitrofs_runtime_test "${PROJECT_SOURCE_DIR}/tests/nitrofs_runtime_test.cpp")
target_link_libraries(nitrofs_runtime_test PRIVATE sky_runtime_enhancements)
if(MSVC)
    target_compile_options(nitrofs_runtime_test PRIVATE /UNDEBUG)
else()
    target_compile_options(nitrofs_runtime_test PRIVATE -UNDEBUG)
endif()
add_test(NAME nitrofs_runtime_test COMMAND nitrofs_runtime_test)

add_executable(rescue_runtime_test "${PROJECT_SOURCE_DIR}/tests/rescue_runtime_test.cpp")
target_link_libraries(rescue_runtime_test PRIVATE sky_runtime_enhancements)
if(MSVC)
    target_compile_options(rescue_runtime_test PRIVATE /UNDEBUG)
else()
    target_compile_options(rescue_runtime_test PRIVATE -UNDEBUG)
endif()
add_test(NAME rescue_runtime_test COMMAND rescue_runtime_test)
