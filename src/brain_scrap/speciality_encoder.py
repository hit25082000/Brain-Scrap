"""Optional offline multilingual passage encoder. Never downloads or sends text."""
from collections import OrderedDict
from functools import lru_cache
import os
from pathlib import Path
from threading import Lock

from .speciality_reference import digest


class LocalEncoder:
    def __init__(self, directory):
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self.np = np
        self.tokenizer = Tokenizer.from_file(str(directory / 'tokenizer.json'))
        self.tokenizer.enable_padding()
        self.tokenizer.enable_truncation(max_length=128)
        options = ort.SessionOptions()
        options.intra_op_num_threads = min(4, os.cpu_count() or 1)
        self.session = ort.InferenceSession(str(directory / 'model_quantized.onnx'), options,
                                            providers=['CPUExecutionProvider'])
        self.inputs = {item.name for item in self.session.get_inputs()}
        self.cache = OrderedDict()
        self.lock = Lock()

    def vectors(self, passages):
        keys = [digest(text) for text in passages]
        with self.lock:
            missing = {key: text for key, text in zip(keys, passages) if key not in self.cache}
            pending = list(missing.items())
            for index in range(0, len(pending), 32):
                group = pending[index:index + 32]
                encoded = self.tokenizer.encode_batch([text for _, text in group])
                mask = self.np.array([item.attention_mask for item in encoded], dtype='int64')
                arrays = {'input_ids': self.np.array([item.ids for item in encoded], dtype='int64'),
                          'attention_mask': mask, 'token_type_ids': self.np.zeros_like(mask)}
                hidden, *_ = self.session.run(None, {name: arrays[name] for name in self.inputs})
                vectors = (hidden * mask[:, :, None]).sum(axis=1) / mask.sum(axis=1)[:, None]
                vectors = (vectors / self.np.linalg.norm(vectors, axis=1, keepdims=True)).astype('float32')
                self.cache.update((key, vector) for (key, _), vector in zip(group, vectors))
            output = self.np.stack([self.cache[key] for key in keys])
            for key in keys:
                self.cache.move_to_end(key)
            while len(self.cache) > 8192:
                self.cache.popitem(last=False)
            return output


@lru_cache(maxsize=1)
def _open(directory):
    try:
        return LocalEncoder(Path(directory))
    except Exception:
        # An unusable optional installation keeps lexical search available.
        return None


def local_encoder():
    directory = os.environ.get('BRAIN_SCRAP_COMMUNITY_ENCODER_DIR')
    if directory and all((Path(directory) / name).is_file()
                         for name in ('tokenizer.json', 'model_quantized.onnx')):
        return _open(directory)
    return None
