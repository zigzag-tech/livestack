## ADDED Requirements

### Requirement: Native staged inference supervision
Windows inference services SHALL supervise existing image and speech worker commands without WSL, contain every descendant in a Job Object, and wait for required CUDA hardware before launch.

#### Scenario: GPU is not installed
- **WHEN** the supervisor starts without a CUDA-capable device
- **THEN** it reports waiting for hardware and launches no inference worker

#### Scenario: Service stops with descendants
- **WHEN** the inference supervisor stops or exits unexpectedly
- **THEN** its worker and all descendant processes are terminated by the owned Job Object

### Requirement: Truthful preparation and activation
The system SHALL distinguish installed software, import checks, model artifacts, running workers, and qualified inference. Staged workers MUST NOT announce fleet membership.

#### Scenario: Worker starts in staging mode
- **WHEN** a worker attaches with announcement explicitly disabled
- **THEN** it retains local residency endpoints without starting direct announcements or mesh registration

#### Scenario: Hardware pending
- **WHEN** dependencies import successfully but the CUDA device is absent
- **THEN** preparation reports software evidence separately and does not claim image or speech inference succeeded

### Requirement: Portable memory measurements
Windows nodes SHALL report measured physical total and available host RAM; unavailable observations MUST remain unknown.

#### Scenario: Windows without psutil
- **WHEN** host memory is sampled without psutil installed
- **THEN** total and available physical memory are read through Windows APIs rather than Linux procfs

### Requirement: Existing model preparation
Preparation SHALL provide native Windows dependency and service configurations for existing Diffusers image, Qwen3-ASR Transformers, and PyTorch TTS workers, recording unresolved optional engines separately.

#### Scenario: Missing optional diarization artifact
- **WHEN** ASR dependencies install but gated diarization weights are unavailable
- **THEN** preparation records diarization as pending without marking it qualified
