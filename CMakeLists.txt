cmake_minimum_required(VERSION 3.23)
project(SkyRecompiled LANGUAGES C CXX)

if(APPLE)
    enable_language(OBJCXX)
endif()

enable_testing()
add_subdirectory(runtime runner_build)
