from __future__ import annotations

import atexit
import gc
import logging
import re
import threading
import time
from pathlib import Path

import comfy.model_management
import folder_paths
from comfy_api.latest import ComfyExtension, io

from .model_files import DEFAULT_MMPROJ, DEFAULT_MODEL, gguf_options, resolve_gguf
from .media import (
    image_content,
    image_grid_content,
    sample_indices_per_second,
    text_content,
)
from .runtime import LlamaServerManager
from .skills import (
    H3_MODE_AUTO,
    H3_MODE_OPTIONS,
    MULTISHOT_SKILL,
    PROMPT_PROFILES,
    PROMPT_PROFILE_STANDARD,
    SKILL_NAMES,
    explicitly_requests_silence,
    is_custom_skill,
    mode_router_prompt,
    multishot_output_issues,
    normalize_model_output,
    output_issues,
    parse_mode_selection,
    parse_skill_selection,
    router_prompt,
    resolve_h3_mode,
    system_prompt,
)

MODEL_DIR = Path(folder_paths.models_dir) / "LLM"
REFERENCE_VIDEO_FPS = 24.0
INFERENCE_LOCK = threading.Lock()
SERVER_MANAGER = LlamaServerManager()
LOGGER = logging.getLogger("ComfyUI.QwenH3Prompt")
GREEN = "\033[92m"
RED = "\033[91m"
RESET = "\033[0m"

atexit.register(SERVER_MANAGER.release)


def _success(message: str) -> None:
    LOGGER.info("%s%s%s", GREEN, message, RESET)


def _failure(message: str) -> None:
    LOGGER.error("%s%s%s", RED, message, RESET)


def _usage_summary(usage: dict[str, int]) -> str:
    prompt_tokens = usage.get("prompt_tokens")
    completion_tokens = usage.get("completion_tokens")
    total_tokens = usage.get("total_tokens")
    if total_tokens is None:
        return "token usage unavailable"
    return (
        f"prompt {prompt_tokens or 0}, completion {completion_tokens or 0}, "
        f"total {total_tokens} tokens"
    )


def _release_node_resources() -> None:
    SERVER_MANAGER.release()
    gc.collect()
    comfy.model_management.soft_empty_cache(force=True)


def _model_options(projector: bool) -> list[str]:
    options = gguf_options(MODEL_DIR, projector)
    fallback = DEFAULT_MMPROJ if projector else DEFAULT_MODEL
    return options or [Path(fallback).name]


def _resolve_model(name: str) -> Path:
    return resolve_gguf(MODEL_DIR, name, LOGGER)


def _autogrow_values(inputs) -> list:
    if not inputs:
        return []

    def index(item):
        match = re.search(r"(\d+)$", item[0])
        return int(match.group(1)) if match else 0

    return [value for _, value in sorted(inputs.items(), key=index) if value is not None]


def _validate_reference_images(images: list) -> None:
    if len(images) > 9:
        raise ValueError(f"At most 9 reference images are supported; got {len(images)}.")
    for image_index, image in enumerate(images, 1):
        image_count = int(image.shape[0])
        if image_count != 1:
            raise ValueError(
                f"Reference image {image_index} must contain exactly one image; got a batch of {image_count}."
            )


def _reference_video_details(
    videos: list,
    sample_frames_per_second: int,
) -> list[tuple]:
    if len(videos) > 3:
        raise ValueError(f"At most 3 reference videos are supported; got {len(videos)}.")
    details = []
    total_duration = 0.0
    for video_index, frames in enumerate(videos, 1):
        frame_count = int(frames.shape[0])
        if frame_count < 1:
            raise ValueError(
                f"Reference video {video_index} must contain at least 1 frame; got {frame_count}."
            )
        source_duration = frame_count / REFERENCE_VIDEO_FPS
        if source_duration > 15.0:
            raise ValueError(
                f"Reference video {video_index} must be at most 15 seconds at 24 fps; "
                f"got {source_duration:.2f}s."
            )
        total_duration += source_duration
        details.append(
            (
                frames,
                frame_count,
                source_duration,
                sample_indices_per_second(
                    frame_count,
                    REFERENCE_VIDEO_FPS,
                    sample_frames_per_second,
                ),
            )
        )
    if total_duration > 15.0:
        raise ValueError(
            f"Reference videos may total at most 15 seconds; got {total_duration:.2f}s."
        )
    return details


def _picture_role(mode: str, picture_index: int) -> str:
    if mode == "i2va":
        return "the target video's first frame"
    if mode == "l2va":
        return "the target video's last frame"
    if mode == "fl2va":
        return "the target video's first frame" if picture_index == 1 else "the target video's last frame"
    return "a general visual reference whose role follows the user request"


def _sampling_settings(think_mode: bool, sampling_mode=None) -> dict[str, float | int]:
    if sampling_mode is not None:
        mode = sampling_mode.get("sampling_mode")
        if mode == "off":
            return dict(temperature=0.0, top_p=1.0, top_k=1, min_p=0.0,
                        presence_penalty=0.0, repetition_penalty=1.0)
        if mode != "on":
            raise ValueError("sampling_mode must be on or off")
        settings = _sampling_settings(think_mode)
        settings.update({key: sampling_mode[key] for key in settings if key in sampling_mode})
        return settings
    if think_mode:
        return {
            "temperature": 1.0,
            "top_p": 0.95,
            "top_k": 20,
            "min_p": 0.0,
            "presence_penalty": 0.0,
            "repetition_penalty": 1.0,
        }
    return {
        "temperature": 0.7,
        "top_p": 0.8,
        "top_k": 20,
        "min_p": 0.0,
        "presence_penalty": 1.5,
        "repetition_penalty": 1.0,
    }


def _user_content(
    prompt: str,
    duration: float,
    images: list,
    video_details: list[tuple],
    mode: str,
) -> tuple[list[dict[str, object]], str]:
    content: list[dict[str, object]] = [
        text_content(f"User request:\n{prompt}\n\nTarget duration: {duration:.2f} seconds."),
    ]
    assets = []
    for picture_index, image in enumerate(images, 1):
        role = _picture_role(mode, picture_index)
        content.append(text_content(f"<Picture {picture_index}>: connected as {role}."))
        content.append(image_content(image))
        assets.append(f"Picture {picture_index}={role}")

    for video_index, details in enumerate(video_details, 1):
        frames, frame_count, source_duration, sample_groups = details
        sampled_frame_count = sum(len(indices) for indices in sample_groups)
        content.append(
            text_content(
                f"<Video {video_index}>: {frame_count} ordered frames at {REFERENCE_VIDEO_FPS:.3f} fps "
                f"({source_duration:.2f} seconds), represented by {sampled_frame_count} sampled frames "
                f"grouped into {len(sample_groups)} chronological one-second contact sheets."
            )
        )
        for second_index, indices in enumerate(sample_groups):
            timestamps = ", ".join(
                f"{frame_index / REFERENCE_VIDEO_FPS:.3f}s" for frame_index in indices
            )
            content.append(
                text_content(
                    f"<Video {video_index}> second {second_index + 1}/{len(sample_groups)} contact sheet. "
                    f"Read cells in row-major chronological order at: {timestamps}."
                )
            )
            content.append(image_grid_content(frames, indices))
        assets.append(
            f"Video {video_index}={source_duration:.2f}s/{sampled_frame_count} sampled frames"
        )
    return content, ", ".join(assets) if assets else "none"


def _tail_frame_context(frame):
    if frame is None or frame.shape[0] == 0:
        return []
    _validate_reference_images([frame])
    return [
        text_content("Continuity context for the prompt writer only: inspect this image for the "
                     "subject's appearance, pose, setting, lighting and camera position. Use those "
                     "observations as the starting scene and apply the user's request. If this is a "
                     "MiniMax H3 Clip Bin placeholder card, ignore it. Describe the scene directly. "
                     "Never mention this image, its source, or assign it a reference label. "
                     "Only separately numbered assets are references available to MiniMax."),
        image_content(frame),
    ]


def _tail_reference_issues(text, picture_count):
    scene = re.sub(r"<d>.*?</d>", "", text, flags=re.DOTALL)
    if (re.search(r"\b(?:tail[-_ ]frame|PrefixStream|handover image)\b", scene, re.I)
            or any(not 1 <= int(n) <= picture_count
                   for n in re.findall(r"<Picture\s+(\d+)>", scene, re.I))):
        return ["Describe the visible scene directly. Remove tail-frame mentions and picture labels "
                "that do not belong to numbered reference images."]
    return []


class QwenH3Prompt(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        models = _model_options(False)
        projectors = _model_options(True)
        return io.Schema(
            node_id="QwenH3PromptLocal",
            display_name="Qwen H3 Prompt (Local)",
            category="😺dzNodes/Qwen_H3_Prompt",
            description="Runs a local llama.cpp server with Qwen3.8 and a discovered H3 Skill from the bundled or custom Skill directories.",
            inputs=[
                io.String.Input(
                    "prompt",
                    multiline=True,
                    dynamic_prompts=True,
                    default="Describe the video or production task.",
                ),
                io.Combo.Input(
                    "skill",
                    options=["auto", *SKILL_NAMES],
                    default="auto",
                    tooltip="Auto routes across bundled and custom Skills, or choose one directly.",
                ),
                io.Float.Input(
                    "duration",
                    default=10.0,
                    min=1.0,
                    max=60.0,
                    step=0.1,
                    tooltip="Target H3 video duration in seconds.",
                ),
                io.Combo.Input(
                    "llm_model",
                    options=models,
                    default=(
                        Path(DEFAULT_MODEL).name
                        if Path(DEFAULT_MODEL).name in models
                        else models[0]
                    ),
                    tooltip="GGUF language model found recursively under ComfyUI/models/LLM.",
                ),
                io.Combo.Input(
                    "vision_model",
                    options=projectors,
                    default=(
                        Path(DEFAULT_MMPROJ).name
                        if Path(DEFAULT_MMPROJ).name in projectors
                        else projectors[0]
                    ),
                    tooltip="GGUF multimodal projector found recursively under ComfyUI/models/LLM.",
                ),
                io.Boolean.Input(
                    "think_mode",
                    display_name="think_mode",
                    default=False,
                    tooltip="Enable model thinking. Sampling is controlled separately by Sampling Mode.",
                ),
                io.Combo.Input(
                    "reasoning_effort",
                    options=["low", "medium", "xhigh"],
                    default="medium",
                    tooltip="Applied only in thinking mode. Medium is the balanced RTX 3090 preset.",
                ),
                io.Int.Input(
                    "seed",
                    default=0,
                    min=0,
                    max=0xFFFFFFFFFFFFFFFF,
                    step=1,
                    control_after_generate=True,
                    tooltip="ComfyUI seed. It is mapped deterministically to llama.cpp's 32-bit seed range.",
                ),
                io.Int.Input(
                    "max_tokens",
                    default=8192,
                    min=256,
                    max=8192,
                    step=128,
                    tooltip="Maximum generated tokens, including thinking when thinking mode is enabled.",
                ),
                io.Int.Input(
                    "video_sample_frames_per_sec",
                    default=2,
                    min=1,
                    max=8,
                    step=1,
                    advanced=True,
                    tooltip="Frames sampled from each second of every reference video. Frames from the same second are sent as one chronological contact sheet.",
                ),
                io.Boolean.Input(
                    "force_unload_model",
                    display_name="force unload model",
                    default=True,
                    tooltip="On stops the node's llama.cpp server and clears its VRAM and system memory after each run. Errors always force an unload.",
                ),
                io.Combo.Input(
                    "prompt_profile",
                    options=list(PROMPT_PROFILES),
                    default=PROMPT_PROFILE_STANDARD,
                    tooltip="Standard preserves the official behavior. Choose the QWEN or Dolphin uncensored fidelity contract for the matching model family.",
                ),
                io.Int.Input(
                    "shot_count",
                    default=3,
                    min=2,
                    max=8,
                    step=1,
                    tooltip="Used by h3-seamless-multishot-writing. Duration is applied to each shot; total runtime is shot_count × duration.",
                ),
                io.String.Input(
                    "additional_system_instructions",
                    multiline=True,
                    dynamic_prompts=True,
                    default="",
                    tooltip="Optional extra instructions appended to the system prompt. Required output format, reference facts, and duration constraints keep precedence.",
                ),
                io.Combo.Input(
                    "h3_model_mode",
                    display_name="H3 model mode",
                    options=list(H3_MODE_OPTIONS),
                    default=H3_MODE_AUTO,
                    tooltip="Auto keeps the existing media/prompt routing. T2VA, I2VA, and FL2VA use the base H3 prompt rules; REF2VA uses the reference prompt rules with media; RefMod uses the same reference prompt rules without input media.",
                ),
                io.DynamicCombo.Input(
                    "sampling_mode",
                    display_name="Sampling Mode",
                    options=[
                        io.DynamicCombo.Option(key="off", inputs=[]),
                        io.DynamicCombo.Option(key="on", inputs=[
                            io.Float.Input("temperature", default=0.7, min=0.0, max=2.0, step=0.01),
                            io.Int.Input("top_k", default=20, min=0, max=1000),
                            io.Float.Input("top_p", default=0.8, min=0.0, max=1.0, step=0.01),
                            io.Float.Input("min_p", default=0.0, min=0.0, max=1.0, step=0.01),
                            io.Float.Input("repetition_penalty", default=1.0, min=0.0, max=5.0, step=0.01),
                            io.Float.Input("presence_penalty", default=1.5, min=-2.0, max=2.0, step=0.01),
                        ]),
                    ],
                    tooltip="On uses the visible sampling settings. Off uses greedy decoding without penalties. Seed remains available above.",
                ),
                io.Combo.Input(
                    "mtp", options=["auto", "on", "off"], default="auto",
                    tooltip="llama.cpp MTP speculative decoding. Auto tries MTP and falls back if startup fails; on requires a compatible runtime and matching MTP weights. Changing this restarts the local server.",
                ),
                io.Combo.Input(
                    "mtp_model", options=["embedded", *gguf_options(MODEL_DIR, False, mtp=True)],
                    default="embedded", optional=True,
                    tooltip="Select a matching mtp-*.gguf draft head or use weights embedded in the main model. Ignored when MTP is off.",
                ),
                io.Autogrow.Input(
                    "reference_images",
                    optional=True,
                    template=io.Autogrow.TemplatePrefix(
                        input=io.Image.Input(
                            "reference_image",
                            tooltip="One reference image. State first-frame or last-frame intent explicitly in the prompt when needed.",
                        ),
                        prefix="reference_image_",
                        min=0,
                        max=9,
                    ),
                ),
                io.Autogrow.Input(
                    "reference_videos",
                    optional=True,
                    template=io.Autogrow.TemplatePrefix(
                        input=io.Image.Input(
                            "reference_video",
                            tooltip="Ordered video frames as an IMAGE batch, compatible with VHS Load Video.",
                        ),
                        prefix="reference_video_",
                        min=0,
                        max=3,
                    ),
                ),
            ],
            outputs=[
                io.String.Output("h3_prompt"),
                io.String.Output("selected_skill"),
                io.String.Output("detected_mode"),
            ],
        )

    @classmethod
    def execute(
        cls,
        prompt,
        skill,
        duration,
        llm_model,
        vision_model,
        think_mode,
        reasoning_effort,
        seed,
        max_tokens,
        video_sample_frames_per_sec,
        force_unload_model,
        prompt_profile,
        shot_count,
        additional_system_instructions="",
        h3_model_mode=H3_MODE_AUTO,
        reference_images=None,
        reference_videos=None,
        sampling_mode=None,
        mtp="auto",
        mtp_model="embedded",
        tail_frame=None,
        session_id=None,
    ) -> io.NodeOutput:
        total_started = time.perf_counter()
        content = None
        messages = None
        repair_messages = None
        LOGGER.info(
            "[Qwen H3] Node execution started | skill=%s | h3_model_mode=%s | prompt_profile=%s | shot_count=%d | think_mode=%s | seed=%d | force_unload_model=%s",
            skill,
            h3_model_mode,
            prompt_profile,
            shot_count,
            think_mode,
            seed,
            force_unload_model,
        )
        try:
            if not prompt.strip():
                raise ValueError("prompt must not be empty")

            stage_started = time.perf_counter()
            LOGGER.info("[Qwen H3] Preparing multimodal input")
            images = _autogrow_values(reference_images)
            videos = _autogrow_values(reference_videos)
            _validate_reference_images(images)
            video_details = _reference_video_details(
                videos,
                video_sample_frames_per_sec,
            )
            plain_chat = session_id is not None and skill == "none"
            mode = "chat" if plain_chat else resolve_h3_mode(h3_model_mode, len(images), len(videos))
            complete_silence = explicitly_requests_silence(prompt)
            model = _resolve_model(llm_model)
            projector = _resolve_model(vision_model)
            draft = _resolve_model(mtp_model) if mtp != "off" and mtp_model != "embedded" else None
            settings = _sampling_settings(think_mode, sampling_mode)
            LOGGER.info(
                "[Qwen H3] Sampling configuration selected | mode=%s | temperature=%.2f | top_p=%.2f | top_k=%d | min_p=%.2f | presence_penalty=%.2f | repetition_penalty=%.2f",
                "thinking" if think_mode else "instruct",
                settings["temperature"],
                settings["top_p"],
                settings["top_k"],
                settings["min_p"],
                settings["presence_penalty"],
                settings["repetition_penalty"],
            )
            LOGGER.info(
                "[Qwen H3] Multimodal input parsed | images=%d | videos=%d | requested_mode=%s | initial_mode=%s | complete_silence=%s | elapsed %.2f s",
                len(images),
                len(videos),
                h3_model_mode,
                mode or "automatic",
                complete_silence,
                time.perf_counter() - stage_started,
            )

            with INFERENCE_LOCK:
                stage_started = time.perf_counter()
                LOGGER.info("[Qwen H3] Unloading ComfyUI models for Qwen")
                comfy.model_management.unload_all_models()
                comfy.model_management.soft_empty_cache()
                LOGGER.info(
                    "[Qwen H3] ComfyUI model cleanup complete | elapsed %.2f s",
                    time.perf_counter() - stage_started,
                )

                stage_started = time.perf_counter()
                LOGGER.info(
                    "[Qwen H3] Model loading started | model=%s | mmproj=%s",
                    model.name,
                    projector.name,
                )
                server, loaded_new = SERVER_MANAGER.acquire(model, projector, mtp=mtp, draft=draft)
                LOGGER.info(
                    "[Qwen H3] Model loading complete | %s | platform=%s | backend=%s | port=%d | elapsed %.2f s",
                    "new model loaded" if loaded_new else "resident model reused",
                    server.runtime_spec.platform_name,
                    server.backend,
                    server.port,
                    time.perf_counter() - stage_started,
                )

                if mode is None:
                    stage_started = time.perf_counter()
                    LOGGER.info(
                        "[Qwen H3] Starting automatic H3 mode routing | images=%d",
                        len(images),
                    )
                    mode_selection, mode_usage = server.chat(
                        mode_router_prompt(prompt, len(images)),
                        seed=seed,
                        max_tokens=16,
                        temperature=0.0,
                        top_p=1.0,
                        top_k=1,
                        min_p=0.0,
                        presence_penalty=0.0,
                        repetition_penalty=1.0,
                        think_mode=False,
                        reasoning_effort="low",
                    )
                    mode = parse_mode_selection(mode_selection, len(images))
                    LOGGER.info(
                        "[Qwen H3] H3 mode routing complete | selected=%s | %s | elapsed %.2f s",
                        mode,
                        _usage_summary(mode_usage),
                        time.perf_counter() - stage_started,
                    )
                elif h3_model_mode == H3_MODE_AUTO:
                    LOGGER.info(
                        "[Qwen H3] H3 mode routing result | selected=%s (deterministic from media counts)",
                        mode,
                    )
                else:
                    LOGGER.info(
                        "[Qwen H3] H3 mode routing result | selected=%s (forced by H3 model mode)",
                        mode,
                    )

                stage_started = time.perf_counter()
                content, asset_summary = _user_content(
                    prompt,
                    duration,
                    images,
                    video_details,
                    mode,
                )
                if plain_chat:
                    content[0] = text_content(prompt)
                tail_context = _tail_frame_context(tail_frame)
                content.extend(tail_context)
                LOGGER.info(
                    "[Qwen H3] Multimodal input ready | mode=%s | assets=%s | elapsed %.2f s",
                    mode,
                    asset_summary,
                    time.perf_counter() - stage_started,
                )

                selected = skill
                if selected == "auto":
                    stage_started = time.perf_counter()
                    LOGGER.info("[Qwen H3] Starting automatic Skill routing")
                    selection, routing_usage = server.chat(
                        router_prompt(prompt, mode, asset_summary),
                        seed=seed,
                        max_tokens=48,
                        temperature=0.0,
                        top_p=1.0,
                        top_k=1,
                        min_p=0.0,
                        presence_penalty=0.0,
                        repetition_penalty=1.0,
                        think_mode=False,
                        reasoning_effort="low",
                    )
                    selected = parse_skill_selection(selection)
                    LOGGER.info(
                        "[Qwen H3] Skill routing complete | selected=%s | %s | elapsed %.2f s",
                        selected,
                        _usage_summary(routing_usage),
                        time.perf_counter() - stage_started,
                    )
                else:
                    LOGGER.info(
                        "[Qwen H3] Skill routing result | selected=%s (manual)",
                        selected,
                    )
                is_multishot = selected == MULTISHOT_SKILL

                history = cls.conversations.get(session_id, []) if session_id is not None else []
                messages = [
                    {
                        "role": "system",
                        "content": (additional_system_instructions.strip() or "You are a helpful assistant.")
                        if plain_chat else system_prompt(
                            selected,
                            mode,
                            duration,
                            prompt_profile=prompt_profile,
                            shot_count=shot_count,
                            additional_system_instructions=additional_system_instructions,
                        ),
                    },
                    *history,
                    {"role": "user", "content": content},
                ]
                stage_started = time.perf_counter()
                LOGGER.info(
                    "[Qwen H3] Inference started | mode=%s | skill=%s | max_tokens=%d",
                    mode,
                    selected,
                    max_tokens,
                )
                result, inference_usage = server.chat(
                    messages,
                    seed=seed,
                    max_tokens=max_tokens,
                    think_mode=think_mode,
                    reasoning_effort=reasoning_effort,
                    **settings,
                )
                LOGGER.info(
                    "[Qwen H3] Inference complete | %s | elapsed %.2f s",
                    _usage_summary(inference_usage),
                    time.perf_counter() - stage_started,
                )

                normalized_result = (result if plain_chat or is_custom_skill(selected) else normalize_model_output(result, None if is_multishot else mode))
                if normalized_result != result:
                    LOGGER.info(
                        "[Qwen H3] Normalized H3 output"
                    )
                result = normalized_result
                LOGGER.info("[Qwen H3] Validating final H3 output")
                if is_multishot:
                    issues = multishot_output_issues(result, shot_count)
                    repair_instruction = (
                        f"Repair the output. Return exactly {shot_count} non-empty H3 shot paragraphs only, "
                        f"separated by exactly {shot_count - 1} lines containing only ---. Preserve the repeated "
                        "shot structure and copy stable identity, clothing, voice, environment, lighting, and "
                        "camera-continuity sentences word-for-word wherever they apply. Remove JSON, Markdown, "
                        "headings, field labels, questions, workflow text, and all text outside the shot blocks. "
                    )
                elif plain_chat or is_custom_skill(selected):
                    issues = ["The output is empty"] if not result.strip() else []
                    repair_instruction = "Answer the user directly. " if plain_chat else "Return the complete content requested by the selected Skill. "
                else:
                    issues = output_issues(
                        result,
                        mode,
                        duration,
                        require_complete_silence=complete_silence,
                    )
                    repair_instruction = (
                        "Repair the output. Return exactly one complete final H3 video prompt only. "
                        "Remove every preface, workflow description, question, clarification, confirmation, "
                        "approval gate, option list, and next-step request. Omit unsupported optional elements "
                        "instead of asking about them. "
                    )
                if tail_context:
                    issues.extend(_tail_reference_issues(result, len(images)))
                if issues:
                    LOGGER.warning(
                        "[Qwen H3] Detected %d output issue(s); starting automatic repair: %s",
                        len(issues),
                        "; ".join(issues),
                    )
                    stage_started = time.perf_counter()
                    repair_messages = [
                        *messages,
                        {"role": "assistant", "content": result},
                        {
                            "role": "user",
                            "content": repair_instruction + "Problems: " + "; ".join(issues),
                        },
                    ]
                    result, repair_usage = server.chat(
                        repair_messages,
                        seed=seed,
                        max_tokens=max_tokens,
                        think_mode=think_mode,
                        reasoning_effort=reasoning_effort,
                        **settings,
                    )
                    LOGGER.info(
                        "[Qwen H3] Automatic repair inference complete | %s | elapsed %.2f s",
                        _usage_summary(repair_usage),
                        time.perf_counter() - stage_started,
                    )
                    normalized_result = (result if plain_chat or is_custom_skill(selected) else normalize_model_output(result, None if is_multishot else mode))
                    if normalized_result != result:
                        LOGGER.info(
                            "[Qwen H3] Normalized H3 output from repaired output"
                        )
                    result = normalized_result
                    if is_multishot:
                        remaining = multishot_output_issues(result, shot_count)
                    elif plain_chat or is_custom_skill(selected):
                        remaining = ["The output is empty"] if not result.strip() else []
                    else:
                        remaining = output_issues(
                            result,
                            mode,
                            duration,
                            require_complete_silence=complete_silence,
                        )
                    if tail_context:
                        remaining.extend(_tail_reference_issues(result, len(images)))
                    if remaining:
                        raise RuntimeError(
                            "Qwen output still violates the final H3 output contract: "
                            + "; ".join(remaining)
                        )
                LOGGER.info("[Qwen H3] Final H3 output validation passed")

                content = None
                messages = None
                repair_messages = None
                if force_unload_model:
                    stage_started = time.perf_counter()
                    LOGGER.info("[Qwen H3] Force-releasing node model, VRAM, and system memory")
                    _release_node_resources()
                    LOGGER.info(
                        "[Qwen H3] Forced resource release complete | elapsed %.2f s",
                        time.perf_counter() - stage_started,
                    )
                else:
                    LOGGER.info(
                        "[Qwen H3] Model unload disabled; the bundled llama.cpp model will remain resident for reuse"
                    )

                if session_id is not None:
                    # Only the current turn's media describe the active clip and its numbered assets.
                    cls.conversations.pop(session_id, None)
                    cls.conversations[session_id] = [
                        *history, {"role": "user", "content": prompt},
                        {"role": "assistant", "content": result},
                    ]
                    if len(cls.conversations) > 32:
                        del cls.conversations[next(iter(cls.conversations))]

            _success(
                f"[Qwen H3] Execution completed successfully | skill={selected} | mode={mode} | "
                f"total elapsed {time.perf_counter() - total_started:.2f} s"
            )
            if session_id is not None:
                return io.NodeOutput(result, selected, mode, ui={"answer": [result], "session_id": [session_id]})
            return io.NodeOutput(result, selected, mode)
        except Exception as error:
            content = None
            messages = None
            repair_messages = None
            try:
                with INFERENCE_LOCK:
                    _release_node_resources()
            except Exception as cleanup_error:  # noqa: BLE001
                _failure(
                    f"[Qwen H3] Cleanup after failure also failed: "
                    f"{type(cleanup_error).__name__}: {cleanup_error}"
                )
            _failure(
                f"[Qwen H3] Execution failed | {type(error).__name__}: {error} | "
                f"total elapsed {time.perf_counter() - total_started:.2f} s"
            )
            raise


class QwenH3PromptPrefixStream(QwenH3Prompt):
    @classmethod
    def define_schema(cls):
        schema = super().define_schema()
        schema.node_id = "QwenH3PromptPrefixStream"
        schema.display_name = "Qwen H3 Prompt (PrefixStream)"
        schema.description = "Use an optional previous clip tail frame as visual context for Qwen."
        schema.inputs.append(io.Image.Input(
            "tail_frame", display_name="Tail Frame", optional=True,
            tooltip="Previous clip's final image. Qwen uses it to describe the next scene.",
        ))
        return schema


class QwenH3Chat(QwenH3PromptPrefixStream):
    conversations = {}

    @classmethod
    def define_schema(cls):
        schema = super().define_schema()
        schema.node_id = "QwenH3Chat"
        schema.display_name = "Qwen H3 Chat (PrefixStream)"
        schema.description = "Chat with Qwen or refine an H3 prompt using conversation history and optional clip continuity."
        schema.is_output_node = True
        schema.inputs = [
            io.Combo.Input("skill", options=["none", "auto", *SKILL_NAMES], default="none",
                           tooltip="Choose none for plain chat, auto for routing, or an H3 skill."),
            io.String.Input("question", multiline=True, default=""),
            *schema.inputs[2:],
            io.String.Input("session_id", default="", tooltip="Conversation identifier for API clients."),
        ]
        schema.outputs[0] = io.String.Output("answer")
        return schema

    @classmethod
    def fingerprint_inputs(cls, **kwargs):
        return float("nan")

    @classmethod
    def execute(cls, question, session_id, **kwargs):
        if not session_id.strip():
            raise ValueError("A session ID is required for chat.")
        return super().execute(prompt=question, session_id=session_id, **kwargs)


class QwenH3PromptExtension(ComfyExtension):
    async def get_node_list(self):
        return [QwenH3Prompt, QwenH3PromptPrefixStream, QwenH3Chat]


async def comfy_entrypoint() -> QwenH3PromptExtension:
    return QwenH3PromptExtension()
