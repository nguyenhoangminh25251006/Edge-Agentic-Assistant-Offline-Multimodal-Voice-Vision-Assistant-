1. Executive Summary of ChangesThe current Diagnostic.png mockup contains static placeholder values (--%) and outdated container names (orchestrator, tts-piper, slm-llama).The expected update transforms the Diagnostic Page into a live 20 Hz telemetry dashboard driven by a background simulation task (container-orchestrator / container-web). It supports dual-hardware benchmarking—comparing the target Arduino® UNO Q (Qualcomm QRB2210 MPU + STM32U585 MCU) against the baseline Raspberry Pi 3B (Cortex-A53 @ 1.2 GHz, 1GB RAM)—and dynamically updates all three UI panels simultaneously.2. Panel 1: Edge Host MPU & Container MicroservicesA. Container Stack RealignmentThe outdated mockup labels are replaced with the 5 canonical containerized microservices defined in the Edge Agentic Assistant (EAA) architecture:Mockup ContainerCorrect Container NameArchitectural RoleProfile A: UNO Q LoadProfile B: Raspberry Pi 3B Load(Missing)container-webHMI Dashboard & FastAPI Web GatewayCPU: 3.1% – 5.8%
RAM: 68 MB – 76 MBCPU: 8.2% – 14.5%
RAM: 82 MB – 95 MBorchestratorcontainer-orchestratorSystem Core (FSM, Safety Arbiter, IPC Worker, Ring Buffer)CPU: 4.6% – 8.2%
RAM: 118 MB – 132 MBCPU: 12.5% – 22.0%
RAM: 142 MB – 165 MB(Missing)container-cvV4L2 Video Ingest & YOLOv8n Edge InferenceCPU: 22.4% – 32.8%
RAM: 215 MB – 248 MBCPU: 38.0% – 58.0%
RAM: 240 MB – 285 MB(Missing)container-sttAudio VAD & Vosk Speech-to-Text EngineCPU: 7.2% – 14.1%
RAM: 128 MB – 152 MBCPU: 15.0% – 28.5%
RAM: 155 MB – 180 MBtts-pipercontainer-ttsPiper Speech Synthesizer & ALSA PlaybackCPU: 0.2% (Idle) / 8.5% (Speech)
RAM: 45 MB – 58 MBCPU: 0.5% (Idle) / 18.2% (Speech)
RAM: 52 MB – 68 MBslm-llama(Removed)(Offloaded to background on-demand inference)(Removed)(Removed)B. Dual-Hardware Target Benchmark Summary┌─────────────────────────────────────────────────────────────────────────────────────────────┐
│                            HOST SYSTEM RESOURCE SIMULATION SUMMARY                          │
├──────────────────────────────┬───────────────────────────────┬──────────────────────────────┤
│ Resource Category            │ Profile A: Arduino UNO Q      │ Profile B: Raspberry Pi 3B   │
├──────────────────────────────┼───────────────────────────────┼──────────────────────────────┤
│ Overall MPU CPU Load         │ 26.0% – 48.5% (Nominal)       │ 62.0% – 89.5% (High Jitter)  │
│ System RAM Utilization       │ 0.48 GB – 0.72 GB / 2.0 GB    │ 0.68 GB – 0.84 GB / 1.0 GB   │
│ RAM Percentage               │ 24.0% – 36.0%                 │ 68.0% – 84.0%                │
│ Disk Storage Utilization     │ 185.3 GB / 256.0 GB (76%)     │ 24.2 GB / 32.0 GB (76%)      │
└──────────────────────────────┴───────────────────────────────┴──────────────────────────────┘
3. Panel 2: Inter-Processor Communication (IPC Bridge)Updates the MessagePack-RPC bridge over /var/run/arduino-router.sock (or /dev/ttyHS1 at 115,200 baud 8N1) under Contract B-03 v1.0:Connection Status: ACTIVE & SYNCHRONIZEDHeartbeat Period: 100 ms (10 Hz liveness pulse)Round-Trip Latency ($RTT$):Profile A (UNO Q Target): Jitters between 4.1 ms and 11.8 ms (Target SLA: $\le 15.0\text{ ms}$).Profile B (Raspberry Pi 3B Baseline): Jitters between 12.4 ms and 38.5 ms (Experiencing context-switch spikes during CV inference).Frame Counters:Total Frames: Monotonically increments on every 20 Hz tick (e.g., 10,420 $\rightarrow$ 10,438 $\rightarrow$ 10,456).CRC Passes: Matches Total Frames (100% frame integrity via CRC-16/CCITT-FALSE).Dropped Frames: 0.4 KB Ring Buffer Occupancy:Outbound Commands Buffer: Dynamic jumping between 256 B (6.2%) and 1,024 B (25.0%).Inbound Telemetry Buffer: Dynamic jumping between 680 B (16.6%) and 2,150 B (52.5%).4. Panel 3: Real-Time MCU & Hardware I/O (STM32U585)Simulates hardware pins, sensors, and power rails sampled by the MCU at 200 Hz and decimated to 20 Hz for the HMI:Digital Input 0 (DI-0 - Physical E-Stop): CLOSED • State: OKDigital Input 1 (DI-1 - E18-D80NK Photoelectric Sensor): Toggles dynamically between CLEAR (85% duty) and BLOCKED (15% duty as cartons pass) • State: OK.PWM Output 0 (PWM-0 - Conveyor Motor Drive): Dynamic jitter between 20.0% and 35.0% under closed-loop PID velocity control ($120\text{ mm/s}$ setpoint).ADC Input 0 (ADC-0 - INA219 Current Shunt): Dynamic jitter between 0.72 A and 1.15 A (Safely below the $2.5\text{A}$ current ceiling) • State: OK.Hardware Power Monitors (Micro-Voltage Rail Jitter):MPU Core Rail (1.8V Nominal): 1.79 V – 1.81 VMCU Core Rail (3.3V Nominal): 3.28 V – 3.32 VMotor Power Rail (24.0V Nominal): 23.85 V – 24.15 V5. Dynamic JSON WebSocket Telemetry Payload (/ws/telemetry)The simulation task emits this unified JSON payload every 50 ms (20 Hz) to keep all three UI panels synchronized:{
  "timestamp": "2026-12-02T00:52:00Z",
  "system_state": "RUNNING",
  "profile": "UNO_Q_TARGET",
  "host_mpu": {
    "cpu_percent": 34.2,
    "ram_used_gb": 0.58,
    "ram_total_gb": 2.0,
    "ram_percent": 29.0,
    "storage_used_gb": 185.3,
    "storage_percent": 76
  },
  "containers": [
    {"name": "container-web", "role": "HMI Dashboard & Gateway", "status": "RUNNING", "cpu_percent": 4.2, "ram_mb": 72, "uptime": "Up 38m"},
    {"name": "container-orchestrator", "role": "FSM & Safety Arbiter", "status": "RUNNING", "cpu_percent": 5.8, "ram_mb": 124, "uptime": "Up 38m"},
    {"name": "container-cv", "role": "Vision & YOLOv8n Ingest", "status": "RUNNING", "cpu_percent": 28.1, "ram_mb": 228, "uptime": "Up 38m"},
    {"name": "container-stt", "role": "Vosk Speech Engine", "status": "RUNNING", "cpu_percent": 9.4, "ram_mb": 136, "uptime": "Up 38m"},
    {"name": "container-tts", "role": "Piper Synthesizer", "status": "RUNNING", "cpu_percent": 0.2, "ram_mb": 48, "uptime": "Up 38m"}
  ],
  "ipc_bridge": {
    "status": "ACTIVE & SYNCHRONIZED",
    "heartbeat_ms": 100,
    "round_trip_ms": 8.74,
    "sla_max_ms": 15.0,
    "frames_total": 10420,
    "crc_passes": 10420,
    "dropped": 0,
    "outbound_buffer_bytes": 412,
    "inbound_buffer_bytes": 1180
  },
  "mcu_hardware_io": {
    "di0_estop": {"value": "CLOSED", "state": "OK"},
    "di1_photoelectric": {"value": "CLEAR", "state": "OK"},
    "pwm0_motor": {"value": "28.4%", "state": "OK"},
    "adc0_current": {"value": "0.85 A", "state": "OK"},
    "power_rails": {
      "mpu_core_1_8v": "1.80 V",
      "mcu_core_3_3v": "3.30 V",
      "motor_power_24_0v": "23.95 V"
    }
  }
}
6. Implementation ChecklistBackend Integration (container-web / container-orchestrator):Run /workspace/scratch/simulate_diagnostics.py to stream dynamic simulation frames into /ws/telemetry.Frontend UI Integration (React.js Diagnostic View):Map host_mpu and containers array to Panel 1.Map ipc_bridge fields to Panel 2.Map mcu_hardware_io to Panel 3.Hardware Profile Toggle:Add a profile selector dropdown (UNO_Q_TARGET vs. PI_3B_BASELINE) on the Diagnostic header to switch live performance curves during testing.


1. Simulation Architecture & Data PipelineThe simulation engine executes as a non-blocking background task inside container-orchestrator (or container-web)1more_horiz. It generates high-frequency telemetry at 10 Hz to 20 Hz (50 ms – 100 ms tick interval) and broadcasts updates across the /ws/telemetry WebSocket channel to update the three HMI panels simultaneously4more_horiz: ┌─────────────────────────────────────────────────────────┐
 │       EAA Real-Time Telemetry Simulation Engine         │
 └────────────────────────────┬────────────────────────────┘
                              │
         ┌────────────────────┴────────────────────┐
         ▼                                         ▼
 ┌─────────────────────────────┐       ┌─────────────────────────────┐
 │ Profile A: Arduino UNO Q    │       │ Profile B: Raspberry Pi 3B  │
 │ (QRB2210 MPU + STM32U585)   │       │ (Baseline Microservice SBC) │
 └──────────────┬──────────────┘       └──────────────┬──────────────┘
                │                                     │
                └──────────────────┬──────────────────┘
                                   │ (20 Hz WebSocket Stream)
                                   ▼
              ┌─────────────────────────────────────────┐
              │           EAA Web HMI Dashboard         │
              │  [ Panel 1 ]  │  [ Panel 2 ]  │ [Panel 3│
              └─────────────────────────────────────────┘
2. Dual Hardware Benchmark SpecificationThe HMI can toggle between two hardware simulation profiles to evaluate system performance and resource utilization7more_horiz:Metric ParameterProfile A: Target Production
(Arduino UNO Q: QRB2210 MPU + STM32U585 MCU)714Profile B: Benchmark Baseline
(Raspberry Pi 3B: Quad Cortex-A53 @ 1.2 GHz, 1GB RAM)15more_horizGrounding & Standard SourceMPU/CPU Clock & Cores4 × ARM Cortex-A53 @ 2.0 GHz + Adreno 702 GPU18194 × ARM Cortex-A53 @ 1.2 GHz (No dedicated NPU/GPU)15more_horizHardware Datasheet / Benchmarks17more_horizSystem Memory (RAM)2.0 GB or 4.0 GB LPDDR4X4181.0 GB LPDDR2 (Single-channel)15more_horizPlatform Specs & Memory Bounds17more_horizOverall CPU Load26.0% – 48.5% (Nominal)42262.0% – 89.5% (High Contention)11more_horizContainerized ECU Benchmarks11more_horizOverall Memory Usage0.48 GB – 0.72 GB / 2.0 GB (24%–36%)4180.68 GB – 0.84 GB / 1.0 GB (68%–84%)15more_horizEdgeBench Memory Bounds17more_horizIPC Control Latency4.1 ms – 11.8 ms (SLA: $\le 15.0\text{ ms}$)1more_horiz12.4 ms – 38.5 ms (Jitter spikes under CV load)15more_horizBlack-Channel IPC Specs26more_horizReal-Time MCU ControlOffloaded to STM32U585 MCU (200 Hz PID, 10 ms E-stop)31more_horizSoftware Emulated / Shared Linux Kernel Driver16more_horizISO 13849-1 / IEC 60204-132333. HMI Panel Data Streams & Jitter ModelsPanel 1: Edge Host MPU & Container Services (Qualcomm QRB2210 / Raspberry Pi 3B)47The simulation continuously calculates system and container-level CPU/RAM metrics with Gaussian noise to mimic live OS execution10more_horiz:Overall CPU Usage Equation: $$\text{CPU}_{\text{total}}(t) = \text{CPU}_{\text{base}} + \sum_{i=1}^{5} \text{CPU}_{\text{container}_i}(t) + \mathcal{N}(0, \sigma^2)$$Microservice Container Metrics Stream:container-web (HMI Dashboard & FastAPI Gateway)13:Status: RUNNING | CPU: 3.1% – 5.8% | RAM: 68 MB – 76 MB | Uptime: Up 38mcontainer-orchestrator (System Core, FSM, Safety Arbiter, Ring Buffer)1more_horiz:Status: RUNNING | CPU: 4.6% – 8.2% | RAM: 118 MB – 132 MB | Uptime: Up 38mcontainer-cv (V4L2 Camera Ingest & YOLOv8n Edge Inference)1more_horiz:Status: RUNNING | CPU: 22.4% – 32.8% | RAM: 215 MB – 248 MB | Uptime: Up 38mcontainer-stt (Audio VAD & Vosk Speech Recognition)1more_horiz:Status: RUNNING | CPU: 7.2% – 14.1% | RAM: 128 MB – 152 MB | Uptime: Up 38mcontainer-tts (Piper TTS Synthesizer & ALSA Player)1more_horiz:Status: RUNNING | CPU: 0.2% (Idle) / 8.5% (Active Speech) | RAM: 45 MB – 58 MB | Uptime: Up 38mPanel 2: Inter-Processor Communication (IPC Bridge) (B-03 v1.0 Contract)3839Simulates the MessagePack-RPC bridge over /var/run/arduino-router.sock (or /dev/ttyHS1 at 115,200 baud)2627:Connection State: ACTIVE & SYNCHRONIZED4Heartbeat Period: 100 ms (10 Hz liveness pulse)22more_horizRound-Trip Latency ($RTT$): Modelled with a lognormal distribution reflecting MessagePack serialization and socket IPC overhead26more_horiz: $$RTT(t) = \mu_{\text{base}} + \exp(\mathcal{N}(0, 0.25)) \quad [\text{Target: } \mu_{\text{base}} = 8.5\text{ ms}, \quad \text{SLA } \le 15.0\text{ ms}]$$Bridge Health Counters:Frames Total ($N_{\text{total}}$): Increments monotonically ($N(t) = N(t-1) + \Delta N$).CRC Passes: Matches $N_{\text{total}}$ under normal operation (100% integrity)42more_horiz.Dropped Frames: 0443.Ring Buffer Occupancy (4 KB Queues):Outbound Commands Buffer: Jumps dynamically between 256 B (6.2%) and 1,024 B (25.0%) during active setpoint changes422.Inbound Telemetry Buffer: Jumps dynamically between 680 B (16.6%) and 2,150 B (52.5%) during 20 Hz stream bursts9more_horiz.Panel 3: Real-Time MCU & Hardware I/O (STM32U585)4more_horizSimulates raw hardware pins, sensors, and power rails sampled by the MCU at 200 Hz and decimated to 20 Hz for the HMI9more_horiz:Digital Input 0 (DI-0 - Physical E-Stop): CLOSED • State: OK47more_horizDigital Input 1 (DI-1 - E18-D80NK Photoelectric Sensor): Toggles between CLEAR (85% duty) and BLOCKED (15% duty as cartons pass) • State: OK47more_horiz.PWM Output 0 (PWM-0 - Conveyor Motor Drive): Jitters around 20.0% – 35.0% under closed-loop PID velocity control ($120\text{ mm/s}$ setpoint)33more_horiz.ADC Input 0 (ADC-0 - INA219 Current Shunt): Jitters between 0.72 A and 1.15 A (Safely below $2.5\text{A}$ current ceiling) • State: OK46more_horiz.Hardware Power Monitors (Voltage Rail Jitter):MPU Core Rail (1.8V Nominal): 1.79 V – 1.81 V5253MCU Core Rail (3.3V Nominal): 3.28 V – 3.32 V4554Motor Power Rail (24.0V Nominal): 23.85 V – 24.15 V494. Canonical JSON WebSocket Payload SchemaThe simulation engine packages and pushes this structured JSON payload over /ws/telemetry on every tick1more_horiz:{
  "timestamp": "2026-12-02T00:48:30Z",
  "system_state": "RUNNING",
  "profile": "UNO_Q_TARGET",
  "host_mpu": {
    "cpu_percent": 34.2,
    "ram_used_gb": 0.58,
    "ram_total_gb": 2.0,
    "ram_percent": 29.0,
    "storage_used_gb": 185.3,
    "storage_percent": 76
  },
  "containers": [
    {"name": "container-web", "status": "RUNNING", "cpu_percent": 4.2, "ram_mb": 72, "uptime": "Up 38m"},
    {"name": "container-orchestrator", "status": "RUNNING", "cpu_percent": 5.8, "ram_mb": 124, "uptime": "Up 38m"},
    {"name": "container-cv", "status": "RUNNING", "cpu_percent": 28.1, "ram_mb": 228, "uptime": "Up 38m"},
    {"name": "container-stt", "status": "RUNNING", "cpu_percent": 9.4, "ram_mb": 136, "uptime": "Up 38m"},
    {"name": "container-tts", "status": "RUNNING", "cpu_percent": 0.2, "ram_mb": 48, "uptime": "Up 38m"}
  ],
  "ipc_bridge": {
    "status": "ACTIVE & SYNCHRONIZED",
    "heartbeat_ms": 100,
    "round_trip_ms": 8.74,
    "sla_max_ms": 15.0,
    "frames_total": 10420,
    "crc_passes": 10420,
    "dropped": 0,
    "outbound_buffer_bytes": 412,
    "inbound_buffer_bytes": 1180
  },
  "mcu_hardware_io": {
    "di0_estop": {"value": "CLOSED", "state": "OK"},
    "di1_photoelectric": {"value": "CLEAR", "state": "OK"},
    "pwm0_motor": {"value": "28.4%", "state": "OK"},
    "adc0_current": {"value": "0.85 A", "state": "OK"},
    "power_rails": {
      "mpu_core_1_8v": "1.80 V",
      "mcu_core_3_3v": "3.30 V",
      "motor_power_24_0v": "23.95 V"
    }
  }
}