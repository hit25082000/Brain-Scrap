"""Download the pinned public encoder into a directory chosen by the operator."""
import argparse
from hashlib import sha256
from pathlib import Path
import tempfile

import httpx

BASE = ('https://huggingface.co/Xenova/paraphrase-multilingual-MiniLM-L12-v2/'
        'resolve/2c4055b12046f11709e9df2c122e59ffbdc2f900/')
FILES = {
    'tokenizer.json': 'b60b6b43406a48bf3638526314f3d232d97058bc93472ff2de930d43686fa441',
    'onnx/model_quantized.onnx': '66fc00f5f29afcaff34092e1bdd20008ca3918265a82fb9695a551e510cc4ebc',
}


def prepare(destination):
    destination.mkdir(parents=True, exist_ok=True)
    for name, expected in FILES.items():
        path = destination / Path(name).name
        if path.is_file():
            with path.open('rb') as file:
                existing = sha256()
                for chunk in iter(lambda: file.read(1048576), b''):
                    existing.update(chunk)
            if existing.hexdigest() == expected:
                continue
            raise ValueError(f'Arquivo diferente já existe em {path}. Escolha outra pasta.')
        with tempfile.TemporaryDirectory(dir=destination) as temporary:
            partial = Path(temporary) / path.name
            count = sha256()
            with httpx.stream('GET', BASE + name, follow_redirects=True, timeout=60) as response, partial.open('wb') as file:
                response.raise_for_status()
                for chunk in response.iter_bytes(chunk_size=1048576):
                    count.update(chunk)
                    file.write(chunk)
            if count.hexdigest() != expected:
                raise ValueError(f'Conteúdo recebido não confere: {name}')
            partial.rename(path)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--directory', required=True, type=Path)
    args = parser.parse_args()
    prepare(args.directory)
    print('Arquivos do encoder verificados.')


if __name__ == '__main__':
    main()
