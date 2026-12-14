"""离线回归：队列满载、初始化帧、HEVC 裸流识别及不同 FFmpeg 的能力隔离。"""
import io
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import stream_engine as engine
from stream_frames import FRAME_INIT, FRAME_KEY, FRAME_DELTA, VideoQueue, iter_video_frames


def check_queue(desktop):
    frames = VideoQueue(3, reset_on_init=desktop)
    for kind in (FRAME_INIT, FRAME_KEY, FRAME_DELTA, FRAME_DELTA):
        frames.enqueue(kind, 0, b'')
    assert frames.get(0)[0] == FRAME_INIT
    frames.enqueue(FRAME_DELTA, 1, b'')  # 已经丢过预测帧，即使有空位也不能再发
    frames.enqueue(FRAME_KEY, 2, b'')
    assert [frames.get(0)[1] for _ in range(3)] == [0, 0, 2]
    for i, kind in enumerate((FRAME_INIT, FRAME_KEY, FRAME_DELTA, FRAME_KEY)):
        frames.enqueue(kind, i, b'')
    assert [frames.get(0)[1] for _ in range(2)] == [0, 3]  # 清旧 GOP，保留 INIT
    frames.enqueue(FRAME_KEY, 4, b'')
    frames.enqueue(FRAME_INIT, 5, b'')
    assert frames.get(0)[1] == (5 if desktop else 4)


def main():
    check_queue(True)
    check_queue(False)
    # HEVC IDR 和普通帧的 NAL 类型与 H.264 不同。
    raw = b''.join(b'\x00\x00\x01' + bytes([kind << 1, 1, 128]) for kind in (19, 1, 1))
    assert [k for k, _ in iter_video_frames(io.BytesIO(raw), 'annexb', 'hevc')] == [FRAME_KEY, FRAME_DELTA]
    with patch.object(engine, '_hevc_probe_cache', {}), patch.object(
            engine, '_probe_output', side_effect=[(False, 'failed'), (True, 'ok')]) as probe:
        assert not engine.probe_hevc('camera')[0]
        assert engine.probe_hevc('desktop')[0]
        assert not engine.probe_hevc('camera')[0]
        assert probe.call_count == 2
    print('PASS stream_frames_check')


if __name__ == '__main__':
    main()
