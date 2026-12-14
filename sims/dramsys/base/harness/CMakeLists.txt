# mlps-dramsys-harness (R6, D65) - TLM-Orakel gegen DRAMSys::DRAMSys.
# Muster: apps/simulator/CMakeLists.txt des DRAMSys-Repos.
find_package(Threads)

add_executable(mlps_dramsys_harness
    main.cpp
)

set_target_properties(mlps_dramsys_harness PROPERTIES OUTPUT_NAME "mlps-dramsys-harness")

target_link_libraries(mlps_dramsys_harness
    PUBLIC
        DRAMSys::DRAMSys
    PRIVATE
        Threads::Threads
)

install(TARGETS mlps_dramsys_harness)
