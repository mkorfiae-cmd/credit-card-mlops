import onnx
from onnxruntime.quantization import QuantType, quantize_dynamic

from src.export_onnx import FP32, INT8


def main():
    INT8.parent.mkdir(parents=True, exist_ok=True)
    quantize_dynamic(str(FP32), str(INT8), weight_type=QuantType.QInt8, per_channel=True)
    graph = onnx.load(INT8)
    onnx.checker.check_model(graph, full_check=True)
    if not any(t.data_type == onnx.TensorProto.INT8 for t in graph.graph.initializer):
        raise ValueError("No INT8 weights in optimized graph")
    print("INT8 bytes:", INT8.stat().st_size)


if __name__ == "__main__":
    main()
