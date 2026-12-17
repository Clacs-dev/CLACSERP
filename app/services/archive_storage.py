"""Camada de armazenamento do arquivo digital de documentos fiscais.

Backend por omissão: a própria base de dados (coluna binária). É durável no Render
(ao contrário do disco, que é efémero) e portável SQLite→PostgreSQL.

Encaixe para a cloud: quando o fornecedor de objecto (ex.: Cloudflare R2 / S3) estiver
definido, implementar `CloudStorage.put/get` e fazer `get_storage()` devolvê-lo conforme
uma definição de configuração. O resto do código (serviço de arquivo, endpoints) não muda,
porque só conhece esta interface.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _slug(value: str) -> str:
    return _SAFE.sub("-", (value or "").strip()) or "-"


def storage_key(company_id: str, year: int, month: int, doc_type: str, doc_number: str) -> str:
    """Caminho lógico no arquivo, organizado por ano/mês (Art. 26.º/27.º).

    Ex.: `<empresa>/2026/12/FT/FT-A-2026-7.pdf`. É também o nome dentro do ZIP exportado.
    """
    return f"{company_id}/{year:04d}/{month:02d}/{doc_type}/{_slug(doc_number)}.pdf"


@dataclass
class StoredBlob:
    backend: str
    key: str
    content: bytes | None  # None quando guardado fora da BD (cloud)


class Storage:
    """Interface de armazenamento. `put` guarda os bytes; `get` devolve-os."""

    backend = "db"

    def put(self, key: str, data: bytes, content_type: str = "application/pdf") -> StoredBlob:
        raise NotImplementedError

    def get(self, archive) -> bytes:  # archive: DocumentArchive
        raise NotImplementedError


class DbStorage(Storage):
    """Guarda o conteúdo na própria linha do arquivo (coluna `content`)."""

    backend = "db"

    def put(self, key: str, data: bytes, content_type: str = "application/pdf") -> StoredBlob:
        return StoredBlob(self.backend, key, data)

    def get(self, archive) -> bytes:
        if archive.content is None:
            raise FileNotFoundError(f"Arquivo {archive.storage_key} sem conteúdo na base.")
        return archive.content


# NOTA (futuro): backend de objecto na cloud (Cloudflare R2 / S3).
# class CloudStorage(Storage):
#     backend = "cloud"
#     def put(self, key, data, content_type="application/pdf"):
#         self._client.put_object(Bucket=..., Key=key, Body=data, ContentType=content_type)
#         return StoredBlob(self.backend, key, None)  # bytes ficam na cloud
#     def get(self, archive):
#         return self._client.get_object(Bucket=..., Key=archive.storage_key)["Body"].read()


def get_storage() -> Storage:
    """Devolve o backend activo. Hoje: base de dados. Futuro: escolher pela config."""
    return DbStorage()
