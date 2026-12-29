"""
Show and set Stretch 4's guarded contact sensitivity from the tray.

Guarded contact stops a joint when it pushes into something. Each joint has its own strength level
('low_strength', 'medium_strength', 'high_strength', or 'off'), set through stretch4_body's
RobotClient: robot.set_guarded_contact_sensitivity() for every joint, or
robot.<joint>.set_guarded_contact_sensitivity() for one.

What the server reports differs by joint:
  - Wrist joints report their level: status['end_of_arm'][joint]['guarded_contact']['sensitivity'].
  - Lift, arm and base only report whether guarded contact is on: status[...]['enable_guarded_mode'].
    For these the tray shows the level it last set itself, or just "On" if it has not set one.
"""

import atexit
from dataclasses import dataclass, field
import threading
import time
from typing import Callable

# Weakest first, so the menu reads from "stops on the least force" to "stops on the most"
LEVEL_ORDER = ['very_low_strength', 'low_strength', 'medium_strength', 'high_strength', 'off']

# A joint whose guarded contact is on, but whose level the server does not report
LEVEL_ON = 'on'
# Joints that are not all at the same level
LEVEL_MIXED = 'mixed'

STEPPER_JOINTS = ['lift', 'arm', 'omnibase']
JOINT_LABELS = {
    'lift': 'Lift',
    'arm': 'Arm',
    'omnibase': 'Base',
    'wrist_yaw': 'Wrist Yaw',
    'wrist_pitch': 'Wrist Pitch',
    'wrist_roll': 'Wrist Roll',
}

POLL_INTERVAL_S = 2.0
# The server publishes status at ~100 Hz, so this long without any means it is gone
STALE_STATUS_S = 5.0


def level_label(level: str | None) -> str:
    """Menu text for a level name, eg 'medium_strength' -> 'Medium'."""
    if level is None:
        return 'Unknown'
    if level == LEVEL_ON:
        return 'On'
    if level == LEVEL_MIXED:
        return 'Mixed'
    if level == 'off':
        return 'Off'
    return level.removesuffix('_strength').replace('_', ' ').title()


def joint_label(joint: str) -> str:
    return JOINT_LABELS.get(joint, joint.replace('_', ' ').title())


def order_levels(names) -> list[str]:
    """The levels in names, weakest first and 'off' last, without the deprecated names (eg 'default')."""
    levels = [n for n in names if n == 'off' or n.endswith('_strength')]
    levels = list(dict.fromkeys(levels))
    known = [n for n in LEVEL_ORDER if n in levels]
    unknown = [n for n in levels if n not in LEVEL_ORDER]
    # Unknown strengths go before 'off', which always comes last
    if 'off' in known:
        return known[:-1] + unknown + ['off']
    return known + unknown


def read_joint_level(status: dict, joint: str) -> str | None:
    """
    The joint's level from the server's status: a level name, 'off', LEVEL_ON if guarded contact is on
    but the level is not reported, or None if the status has nothing for the joint.
    """
    try:
        if joint in ('lift', 'arm'):
            enabled = status[joint]['motor']['enable_guarded_mode']
            return LEVEL_ON if enabled else 'off'

        if joint == 'omnibase':
            wheels = [v for k, v in status['omnibase'].items() if k.startswith('wheel_') and isinstance(v, dict)]
            if not wheels:
                return None
            return LEVEL_ON if any(w['enable_guarded_mode'] for w in wheels) else 'off'

        gc = status['end_of_arm'][joint]['guarded_contact']
        if not gc.get('enabled', True):
            return 'off'
        return gc.get('sensitivity')
    except (KeyError, TypeError):
        return None


def summarize_levels(levels) -> str | None:
    """
    One level for the whole robot: the joints' common level, LEVEL_MIXED if they differ, None if none is known.
    A joint that is on at an unreported level (LEVEL_ON) agrees with any level but 'off', so a robot whose wrist
    reports medium_strength and whose lift says only "on" is shown at medium_strength.
    """
    known = set(lv for lv in levels if lv is not None)
    if not known:
        return None
    if len(known) == 1:
        return known.pop()
    reported = known - {LEVEL_ON}
    if LEVEL_ON in known and len(reported) == 1 and 'off' not in reported:
        return reported.pop()
    return LEVEL_MIXED


@dataclass
class JointSensitivity:
    joint: str
    levels: list[str]  # What the joint can be set to
    level: str | None = None  # What it is at now (see read_joint_level)

    @property
    def label(self) -> str:
        return joint_label(self.joint)


@dataclass
class SensitivitySnapshot:
    connected: bool = False
    joints: list[JointSensitivity] = field(default_factory=list)
    robot_levels: list[str] = field(default_factory=list)  # What robot.set_guarded_contact_sensitivity() takes

    @property
    def overall(self) -> str | None:
        return summarize_levels(j.level for j in self.joints)


class ContactSensitivityMonitor:
    """
    Keeps the joints' guarded contact levels up to date from the Stretch Body Server, and sets them.

    It holds one RobotClient for the life of the tray. RobotClient.stop() (which __del__ also calls) puts
    the base in freewheel and the lift and arm in safety mode, so the client is never stopped or replaced;
    a lost server is reconnected to with startup() on the same client.
    """

    def __init__(self, logger, on_change: Callable[[], None], notify: Callable[[str], None],
                 robot_factory: Callable[[], object] | None = None, poll_interval_s: float = POLL_INTERVAL_S):
        self.logger = logger
        self.on_change = on_change
        self.notify = notify
        self._robot_factory = robot_factory or _make_robot_client
        self._poll_interval_s = poll_interval_s

        self._robot = None
        self._robot_lock = threading.Lock()  # One thread at a time talks to the robot client
        self._snapshot_lock = threading.Lock()
        self._snapshot = SensitivitySnapshot()
        # Levels the tray set on joints that do not report theirs (lift, arm, base), cleared on reconnect
        self._set_levels: dict[str, str] = {}
        self._last_status_time = 0.0
        self._running = False
        self._thread: threading.Thread | None = None

    # ---- public ------------------------------------------------------------------------------------

    @property
    def snapshot(self) -> SensitivitySnapshot:
        with self._snapshot_lock:
            return self._snapshot

    def start(self):
        self._running = True
        atexit.register(self.stop)  # Before interpreter teardown can run RobotClient.__del__
        self._thread = threading.Thread(target=self._poll_loop, name="ContactSensitivityMonitor", daemon=True)
        self._thread.start()

    def stop(self):
        self._running = False
        with self._robot_lock:
            if self._robot is not None:
                # Make RobotClient.stop() (run by __del__ at exit) a no-op, so quitting the tray doesn't
                # freewheel the base or stop the joints of whoever is driving the robot
                self._robot.is_valid = False

    def set_level(self, level: str, joint: str | None = None):
        """Set one joint's level, or every joint's if joint is None. Runs in the background."""
        threading.Thread(target=self._set_level, args=(level, joint), daemon=True).start()

    def refresh(self):
        """Read the levels now, in the background."""
        threading.Thread(target=self._refresh, daemon=True).start()

    # ---- polling -----------------------------------------------------------------------------------

    def _poll_loop(self):
        while self._running:
            try:
                self._refresh()
            except Exception as e:
                self.logger.error(f"Contact sensitivity: error reading status: {e}")
            time.sleep(self._poll_interval_s)

    def _refresh(self):
        with self._robot_lock:
            snapshot = self._read()
        self._publish(snapshot)

    def _read(self) -> SensitivitySnapshot:
        """Pull the latest status, connecting first if needed. Call with _robot_lock held."""
        robot = self._ensure_connected()
        if robot is None:
            return SensitivitySnapshot(connected=False)

        try:
            got_status = robot.pull_status(blocking=False)
        except Exception as e:
            self.logger.warning(f"Contact sensitivity: lost the Stretch Body Server ({e}), reconnecting")
            self._disconnect()
            return SensitivitySnapshot(connected=False)

        if got_status:
            self._last_status_time = time.monotonic()
        elif time.monotonic() - self._last_status_time > STALE_STATUS_S:
            self.logger.warning("Contact sensitivity: no status from the Stretch Body Server, reconnecting")
            self._disconnect()
            return SensitivitySnapshot(connected=False)

        joints = []
        for joint, client in self._joint_clients(robot).items():
            levels = order_levels(client.get_guarded_contact_modes())
            if not levels:
                continue  # eg the gripper, which has no guarded contact
            level = read_joint_level(robot.status, joint)
            if level == 'off':
                self._set_levels.pop(joint, None)
            elif level == LEVEL_ON and joint in self._set_levels:
                level = self._set_levels[joint]
            joints.append(JointSensitivity(joint=joint, levels=levels, level=level))

        return SensitivitySnapshot(
            connected=True,
            joints=joints,
            robot_levels=order_levels(robot.get_guarded_contact_modes()),
        )

    def _ensure_connected(self):
        if self._robot is not None and getattr(self._robot, 'is_valid', False):
            return self._robot
        try:
            if self._robot is None:
                self._robot = self._robot_factory()
            if not self._robot.startup(verbose=False, allow_different_user_connection=True):
                return None
        except Exception as e:
            self.logger.debug(f"Contact sensitivity: could not connect to the Stretch Body Server: {e}")
            return None
        self._set_levels.clear()  # Possibly a new server, which starts at its default levels
        self._last_status_time = time.monotonic()
        self.logger.info("Contact sensitivity: connected to the Stretch Body Server")
        return self._robot

    def _disconnect(self):
        # Not robot.stop(): see the class docstring. startup() reconnects on the next poll.
        if self._robot is not None:
            self._robot.is_valid = False

    def _publish(self, snapshot: SensitivitySnapshot):
        with self._snapshot_lock:
            changed = snapshot != self._snapshot
            self._snapshot = snapshot
        if changed:
            self.logger.info(
                f"Contact sensitivity: {level_label(snapshot.overall)} "
                + ", ".join(f"{j.joint}={j.level}" for j in snapshot.joints)
            )
            self.on_change()

    @staticmethod
    def _joint_clients(robot) -> dict:
        """The robot's joint clients, by joint name: the lift, arm and base, then the end of arm joints."""
        clients = {}
        for name in STEPPER_JOINTS:
            if name in robot.subsystems:
                clients[name] = robot.subsystems[name]
        eoa = robot.subsystems.get('end_of_arm')
        if eoa is not None:
            for name in getattr(eoa, 'joints', []):
                client = getattr(eoa, name, None)
                if client is not None and hasattr(client, 'get_guarded_contact_modes'):
                    clients[name] = client
        return clients

    # ---- setting -----------------------------------------------------------------------------------

    def _set_level(self, level: str, joint: str | None):
        what = "all joints" if joint is None else joint_label(joint)
        try:
            with self._robot_lock:
                robot = self._ensure_connected()
                if robot is None:
                    self.notify("Could not set contact sensitivity: the Stretch Body Server is not running.")
                    return

                clients = self._joint_clients(robot)
                if joint is None:
                    robot.set_guarded_contact_sensitivity(level)
                    targets = list(clients)
                else:
                    clients[joint].set_guarded_contact_sensitivity(level)
                    targets = [joint]

                # Settings only, not motion: don't take (or need) control of the robot
                robot.push_command(ignore_control_lock=True)

                for t in targets:
                    if t in STEPPER_JOINTS:
                        if level == 'off':
                            self._set_levels.pop(t, None)
                        else:
                            self._set_levels[t] = level

            self.logger.info(f"Contact sensitivity: set {what} to {level}")
            self.notify(f"Contact sensitivity: {what} set to {level_label(level)}")
        except Exception as e:
            self.logger.error(f"Contact sensitivity: could not set {what} to {level}: {e}")
            self.notify(f"Could not set contact sensitivity for {what}: {e}")
            return

        # Give the server a moment to apply it, so the menu shows the new level
        time.sleep(0.3)
        self._refresh()


def _make_robot_client():
    import stretch4_body.robot.robot_client as rc  # type:ignore
    return rc.RobotClient()


class MockRobotClient:
    """A stand-in RobotClient for STRETCH_TRAY_MOCK, with the joints and status shape of stretch4_body main."""

    class _Joint:
        def __init__(self, robot, name, levels):
            self._robot, self._name, self._levels = robot, name, levels

        def get_guarded_contact_modes(self):
            return list(self._levels)

        def set_guarded_contact_sensitivity(self, mode_name=None):
            self._robot._levels[self._name] = mode_name or 'medium_strength'

    class _EndOfArm:
        def __init__(self, robot, joints):
            self.joints = joints + ['stretch_gripper']
            for j in joints:
                setattr(self, j, MockRobotClient._Joint(robot, j, MockRobotClient.LEVELS))
            self.stretch_gripper = MockRobotClient._Joint(robot, 'stretch_gripper', [])

    LEVELS = ['off', 'medium_strength', 'low_strength', 'high_strength']

    def __init__(self):
        self.is_valid = False
        self._levels = {j: 'medium_strength' for j in ['lift', 'arm', 'omnibase', 'wrist_yaw', 'wrist_pitch', 'wrist_roll']}
        self.subsystems = {j: MockRobotClient._Joint(self, j, self.LEVELS) for j in STEPPER_JOINTS}
        self.subsystems['end_of_arm'] = MockRobotClient._EndOfArm(self, ['wrist_pitch', 'wrist_roll', 'wrist_yaw'])
        self.status = {}

    def startup(self, **kwargs):
        self.is_valid = True
        return True

    def get_guarded_contact_modes(self):
        return self.LEVELS + ['default', 'strong_manipulation']

    def set_guarded_contact_sensitivity(self, mode_name=None):
        for j in self._levels:
            self._levels[j] = mode_name or 'medium_strength'

    def push_command(self, **kwargs):
        return True

    def pull_status(self, blocking=True):
        on = {j: int(lv != 'off') for j, lv in self._levels.items()}
        self.status = {
            'lift': {'motor': {'enable_guarded_mode': on['lift']}},
            'arm': {'motor': {'enable_guarded_mode': on['arm']}},
            'omnibase': {f'wheel_{i}': {'enable_guarded_mode': on['omnibase']} for i in range(3)},
            'end_of_arm': {
                j: {'enable_guarded_mode': on[j],
                    'guarded_contact': {'enabled': bool(on[j]), 'sensitivity': self._levels[j]}}
                for j in ['wrist_pitch', 'wrist_roll', 'wrist_yaw']
            },
        }
        return True
