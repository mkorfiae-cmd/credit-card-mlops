import numpy as np
import onnxruntime as ort


class Runtime:
    def __init__(self, path, device="cpu"):
        options = ort.SessionOptions()
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        options.intra_op_num_threads = 1
        provider = "CUDAExecutionProvider" if device == "cuda" else "CPUExecutionProvider"
        if provider not in ort.get_available_providers():
            raise RuntimeError(f"Missing {provider}")
        self.session = ort.InferenceSession(str(path), options, providers=[provider])
        self.session.disable_fallback()
        if self.session.get_providers()[0] != provider:
            raise RuntimeError(f"Inactive {provider}")
        self.version = ort.__version__

    def __call__(self, x):
        input_feed = {"features": np.asarray(x, dtype=np.float32)}
        output = self.session.run(output_names=["probability"], input_feed=input_feed)
        return output[0].ravel()

    def close(self):
        self.session = None
