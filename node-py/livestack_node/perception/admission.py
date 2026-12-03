"""Pure construction of Harmony perception admission requests."""

LOCATEANYTHING_CUDA_UNIT = "ground_locateanything_nvidia_3b"
LOCATEANYTHING_MLX_UNIT = "ground_locateanything_mlx_3b_8bit"
DEEPSEEK_OCR2_UNIT = "recognize_deepseek_ocr2"
HUNYUAN_OCR_UNIT = "recognize_hunyuan_ocr"
GLM_OCR_UNIT = "recognize_glm_ocr"
PADDLEOCR_VL_UNIT = "perceive_paddleocr_vl"
PADDLEOCR_V6_UNIT = "perceive_paddleocr_v6_medium"
SAM21_UNIT = "segment_sam21_small"


def deadline_wait_s(request: dict) -> float:
    """How long the broker may hold this request for room: its own `limits.deadlineMs`
    (capped at an hour), else 0. Without it a perception request with a 600 s deadline was
    refused at once ("the planner could not place it") while a card was briefly full
    (xc-tower-ubuntu 2026-12-04)."""
    ms = ((request or {}).get("limits") or {}).get("deadlineMs")
    if isinstance(ms, (int, float)) and not isinstance(ms, bool) and ms > 0:
        return float(min(3600.0, ms / 1000.0))
    return 0.0


def broker_admission_payload(request_id: str, owner: str,
                             kind: str = LOCATEANYTHING_CUDA_UNIT, wait_s: float = 0.0) -> dict:
    """Realm scopes ingress authorization; it is never a placement selector."""
    return {
        "id": request_id,
        "kind": kind,
        "owner": owner,
        "owner_asserted": True,
        **({"wait_s": wait_s} if wait_s > 0 else {}),
    }
