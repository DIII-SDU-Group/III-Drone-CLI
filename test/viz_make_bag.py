"""Writes a small MCAP flight for `iii viz play` tests (run in the devcontainer).

    python3 viz_make_bag.py <flight folder>

Two bag folders (rosbag, rosbag_2, as after a recorder restart), each 2 s of
/tf at 50 Hz, the static TF, a trajectory path, and a topic no profile shows.
"""

import sys
from pathlib import Path

import rclpy.serialization
from rclpy.time import Time
import rosbag2_py
from rosbag2_py._storage import QoS
from geometry_msgs.msg import PoseStamped, TransformStamped
from nav_msgs.msg import Path as PathMsg
from std_msgs.msg import String
from tf2_msgs.msg import TFMessage

LATCHED = "latched"


def write(folder: Path, start_ns: int) -> None:
    writer = rosbag2_py.SequentialWriter()
    writer.open(rosbag2_py.StorageOptions(uri=str(folder), storage_id="mcap"), rosbag2_py.ConverterOptions("", ""))
    topics = [("/tf", "tf2_msgs/msg/TFMessage", ""), ("/tf_static", "tf2_msgs/msg/TFMessage", LATCHED),
              ("/control/trajectory_generator/trajectory_path", "nav_msgs/msg/Path", ""),
              ("/not_in_any_profile", "std_msgs/msg/String", "")]
    for index, (name, kind, qos) in enumerate(topics):
        offered = [QoS(1).reliable().transient_local()] if qos == LATCHED else []
        writer.create_topic(rosbag2_py.TopicMetadata(id=index, name=name, type=kind, serialization_format="cdr",
                                                      offered_qos_profiles=offered))
    static = TransformStamped()
    static.header.frame_id, static.child_frame_id = "drone", "mmwave"
    static.transform.rotation.w = 1.0
    writer.write("/tf_static", rclpy.serialization.serialize_message(TFMessage(transforms=[static])), start_ns)
    path = PathMsg()
    path.header.frame_id = "world"
    path.poses = [PoseStamped() for _ in range(3)]
    writer.write("/control/trajectory_generator/trajectory_path", rclpy.serialization.serialize_message(path),
                 start_ns + 1_000_000)
    for i in range(100):
        stamp = start_ns + i * 20_000_000
        transform = TransformStamped()
        transform.header.stamp = Time(nanoseconds=stamp).to_msg()
        transform.header.frame_id, transform.child_frame_id = "world", "drone"
        transform.transform.translation.z = i * 0.01
        transform.transform.rotation.w = 1.0
        writer.write("/tf", rclpy.serialization.serialize_message(TFMessage(transforms=[transform])), stamp)
        writer.write("/not_in_any_profile", rclpy.serialization.serialize_message(String(data="x")), stamp)
    del writer


def main() -> int:
    flight = Path(sys.argv[1])
    flight.mkdir(parents=True, exist_ok=True)
    start = 1_796_300_000_000_000_000
    write(flight / "rosbag", start)
    write(flight / "rosbag_2", start + 10_000_000_000)
    (flight / "flight.yaml").write_text(
        f"id: {flight.name}\nprofile: sim\nflown: true\nrosbag: {{directories: [rosbag, rosbag_2]}}\n"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
