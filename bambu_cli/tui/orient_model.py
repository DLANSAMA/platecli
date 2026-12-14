"""The pose being chosen on the orientation screen, kept in CLI vocabulary (view layer only).

Every key on the screen turns into an ``OrientRequest`` (the same object
``--orient`` / ``--face`` / ``--rotate`` build), and the pose shown is
``plan_orientation`` of that request: exactly what ``plate slice`` would slice
with the matching flags, which the screen prints so the pose can be repeated
from the CLI. The screen opens on the default pose (``DEFAULT_ORIENT_MODE``,
auto), the one Prepare slices when nobody opens it. Nothing here knows about
Textual.

Turns stack on top of the face: ``f`` picks a face and clears the turns, then
``x``/``y``/``z`` and ``[``/``]`` turn the model from there, the way
``--face 2 --rotate z=15`` does. Turns about the same axis in a row merge into
one (``z=15`` twice is ``z=30``), so the flags stay short.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, replace

from bambu_cli.constants import DEFAULT_ORIENT_MODE
from bambu_cli.mesh import (
    Analyzer,
    LoadedModel,
    Mesh,
    MeshError,
    OrientPlan,
    OrientRequest,
    describe_turn,
    is_3mf_sliced,
    is_identity,
    load_model,
    plan_orientation,
)
from bambu_cli.slicer.orientation import parse_orientation_summary, request_flags
from bambu_cli.textsafe import display_safe
from bambu_cli.tui.keymap import ORIENT_AUTO_KEY, ORIENT_KEY, ORIENT_RESET_KEY, key_label

QUARTER_TURN = 90.0
SPIN_STEP = 15.0
# The render views a person can cycle through, in order.
VIEW_ORDER = ("iso", "front", "side", "top")
VIEW_NAMES = {"iso": "from above", "front": "from the front", "side": "from the side", "top": "from the top"}

_ORIENTABLE = (".stl", ".obj", ".3mf")
# What Prepare slices when the orientation screen was never opened.
DEFAULT_REQUEST = OrientRequest(mode=DEFAULT_ORIENT_MODE)


@dataclass(frozen=True)
class LoadedPreviewModel:
    """A validated model mesh ready to be drawn, without face ranking."""

    name: str
    model: LoadedModel

    @property
    def mesh(self) -> Mesh:
        return self.model.mesh


@dataclass(frozen=True)
class LoadedPoseModel:
    """A model ready to be posed: its mesh, analysed once, and the name to show."""

    name: str
    model: LoadedModel
    analyzer: Analyzer

    @property
    def mesh(self) -> Mesh:
        return self.model.mesh


def load_preview_model(path: str) -> LoadedPreviewModel:
    """Read and validate ``path`` (STL, OBJ or an unsliced 3MF with one object) without ranking faces.

    Raises ``MeshError`` with a message to show, for a file that cannot be
    posed: a sliced 3MF (its pose is fixed in the G-code), a 3MF with several
    objects, or anything unreadable.
    """
    name = display_safe(os.path.basename(path))
    ext = os.path.splitext(path)[1].lower()
    if ext not in _ORIENTABLE:
        raise MeshError(f"{name} is not a model platecli can turn (STL, OBJ, STEP or an unsliced 3MF).")
    if ext == ".3mf" and is_3mf_sliced(path):
        raise MeshError(f"{name} is already sliced, so its orientation is fixed in the G-code.")
    model = load_model(path)
    if model.object_count != 1:
        raise MeshError(
            f"{name} places {model.object_count} objects; platecli turns a 3MF with exactly one. "
            "Orient it in OrcaSlicer, or export the part you want as STL."
        )
    return LoadedPreviewModel(name=name, model=model)


def analyze_pose_model(preview: LoadedPreviewModel) -> LoadedPoseModel:
    """Rank faces for an already-loaded preview model."""
    analyzer = Analyzer(preview.model.mesh)
    analyzer.rank()  # rank once here, off the UI thread; plans reuse it
    return LoadedPoseModel(name=preview.name, model=preview.model, analyzer=analyzer)


def load_pose_model(path: str) -> LoadedPoseModel:
    """Read and analyse ``path`` (STL, OBJ or an unsliced 3MF with one object).

    Raises ``MeshError`` with a message to show, for a file that cannot be
    posed: a sliced 3MF (its pose is fixed in the G-code), a 3MF with several
    objects, or anything unreadable.
    """
    return analyze_pose_model(load_preview_model(path))


def _normalized(degrees: float) -> float:
    """``degrees`` folded into (-180, 180]."""
    folded = degrees % 360.0
    return folded - 360.0 if folded > 180.0 else folded


def with_turn(request: OrientRequest, axis: str, degrees: float) -> OrientRequest:
    """``request`` turned ``degrees`` more about ``axis``, merged into a trailing turn on that axis."""
    turns = list(request.rotations)
    if turns and turns[-1][0] == axis:
        degrees += turns.pop()[1]
    degrees = _normalized(degrees)
    if abs(degrees) > 1e-9:
        turns.append((axis, degrees))
    return replace(request, rotations=tuple(turns))


def flags(request: OrientRequest) -> str:
    """The CLI flags that select this pose ("" for the default pose, which needs none)."""
    return request_flags(request)


def pose_line(summary: dict | None) -> tuple[str, bool] | None:
    """The line beside the prepare screen's picture of the sliced pose, and whether it warns.

    Says when auto turned the model and how to keep the file's orientation
    instead (``o``, then ``0``). None when there is no pose to talk about.
    """
    parsed = parse_orientation_summary(summary)
    if parsed is None:
        return None
    if parsed.auto_failed:
        return "Auto could not read this model, so it is sliced as exported.", True
    orient_key = key_label(ORIENT_KEY)
    auto_key = key_label(ORIENT_AUTO_KEY)
    reset_key = key_label(ORIENT_RESET_KEY)
    tips = parsed.tips_over
    tip_suffix = " · it may tip over" if tips else ""
    if parsed.mode == "keep" and not parsed.rotations:
        if parsed.unstable_keep:
            return (
                f"As exported it rests on a point or an edge · {orient_key}, then {auto_key}, lays it on its best face",
                True,
            )
        return f"As exported{tip_suffix} · {orient_key} changes it", tips
    if parsed.mode == "auto" and not parsed.rotations:
        if parsed.turned:
            line = (
                f"Auto turned this model {parsed.turned} · {orient_key}, then {reset_key}, keeps the file's orientation"
            )
        else:
            line = f"Auto: it already lies on its best face, as exported · {orient_key} changes it"
        return f"{line}{tip_suffix}", tips
    base = f"Face {parsed.face}" if parsed.mode == "face" else ("Auto" if parsed.mode == "auto" else "As exported")
    turns = ", ".join(parsed.rotations)
    what = f"{base} + {turns}" if turns else base
    moved = f"turned {parsed.turned} from the file" if parsed.turned else "the file's own pose"
    return f"{what}: {moved}{tip_suffix} · {orient_key} changes it", tips


class PoseEditor:
    """The request under construction and its plan, one key at a time."""

    def __init__(self, loaded: LoadedPoseModel, request: OrientRequest | None = None) -> None:
        self.loaded = loaded
        self.view = VIEW_ORDER[0]
        self._planned_request: OrientRequest = DEFAULT_REQUEST
        start = request or DEFAULT_REQUEST
        try:
            self._set(start)
        except ValueError:
            # A face number from an earlier model this one does not have.
            self._set(DEFAULT_REQUEST)

    def _set(self, request: OrientRequest) -> None:
        self.plan: OrientPlan = plan_orientation(self.loaded.mesh, request, self.loaded.analyzer)
        self.request = request
        self._planned_request = request

    @property
    def planned_request(self) -> OrientRequest:
        """The request that ``self.plan`` was last computed for."""
        return self._planned_request

    def apply_plan(self, request: OrientRequest, plan: OrientPlan) -> None:
        """Install a plan computed off the UI thread for ``request``."""
        self.plan = plan
        self._planned_request = request

    @property
    def face_count(self) -> int:
        return len(self.plan.faces)

    def _next_face_request(self, step: int = 1) -> OrientRequest | None:
        count = self.face_count
        if count == 0:
            return None
        if self.request.face is None:
            target = 1 if step > 0 else count
            current_face = self.plan.face if self._planned_request == self.request else None
            if target == current_face and count > 1:
                target = target % count + 1 if step > 0 else target - 1
        else:
            target = (self.request.face - 1 + step) % count + 1
        return OrientRequest(face=target)

    def queue_next_face(self, step: int = 1) -> None:
        """Advance the requested face without running ``plan_orientation``."""
        request = self._next_face_request(step)
        if request is not None:
            self.request = request

    def queue_turn(self, axis: str, degrees: float) -> None:
        """Append a turn to the requested pose without running ``plan_orientation``."""
        self.request = with_turn(self.request, axis, degrees)

    def queue_auto(self) -> None:
        """Request the auto pose without running ``plan_orientation``."""
        self.request = OrientRequest(mode="auto")

    def queue_reset(self) -> None:
        """Request the exported pose without running ``plan_orientation``."""
        self.request = OrientRequest(mode="keep")

    def next_face(self, step: int = 1) -> None:
        """Lay the model on the next (or previous) ranked face; turns are cleared.

        From a pose no face was chosen for (as exported, or turned by hand),
        ``f`` starts at face 1, the best, and ``F`` at the last.
        """
        request = self._next_face_request(step)
        if request is not None:
            self._set(request)

    def turn(self, axis: str, degrees: float) -> None:
        self._set(with_turn(self.request, axis, degrees))

    def auto(self) -> None:
        self._set(OrientRequest(mode="auto"))

    def reset(self) -> None:
        """``0``: the pose the file was exported in."""
        self._set(OrientRequest(mode="keep"))

    def cycle_view(self) -> None:
        self.view = VIEW_ORDER[(VIEW_ORDER.index(self.view) + 1) % len(VIEW_ORDER)]

    def result(self) -> OrientRequest:
        """What the prepare screen should slice: always the pose on screen, never "the default".

        Explicit even when it is the default pose, so the slice resolves it
        the way this screen did (the default skips auto on a very big file;
        a pose someone looked at does not).
        """
        return self.request

    def describe(self) -> str:
        request = self.request
        if request.changes_pose:
            return request.describe()
        return "as exported"

    def facts(self) -> list[tuple[str, str]]:
        """``(label, value)`` rows describing the current pose."""
        pose = self.plan.pose
        sx, sy, sz = pose.size
        rows = [
            ("Pose", self.describe()),
            ("Turned", describe_turn(self.plan.rotation) or "no, as exported"),
            ("Height", f"{pose.height:.1f} mm"),
            ("Footprint", f"{sx:.0f} × {sy:.0f} mm"),
            ("On the bed", f"{pose.contact_area:.0f} mm²"),
            ("Overhang", f"{pose.overhang_area:.0f} mm² (orange)"),
            ("Stands", "yes" if pose.stable else "no: it may tip over"),
            ("CLI", flags(self.request) or "(no flags needed)"),
        ]
        if self.plan.warning:
            rows.insert(
                0, ("Note", f"it rests on a point or an edge as exported; press {key_label(ORIENT_AUTO_KEY)} for auto")
            )
        return rows

    def face_rows(self) -> list[tuple[bool, str]]:
        """One line per ranked face, flagged when it is the current pose (fits 38 cells)."""
        rows = []
        for n, pose in enumerate(self.plan.faces, 1):
            tag = "auto" if n == 1 else ("exported" if is_identity(pose.rotation) else "")
            stands = "yes" if pose.stable else "tips"
            line = f"{n:>2}  {pose.height:>7.1f}  {pose.contact_area:>7.0f}  {stands:<6} {tag}".rstrip()
            rows.append((n == self.plan.face, line))
        return rows


FACE_HEADER = " #  tall mm  bed mm²  stands"
