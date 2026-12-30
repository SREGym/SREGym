# syntax=docker/dockerfile:1.7
# The model behind llm_context_window_astronomy_shop's llama.cpp server. It is
# baked into an image so that kind nodes pull it like any other image: a
# filtered run blocks pods from reaching the internet, so the server cannot
# download it at deploy time. The llm Deployment's init container copies the
# file into the server's volume.
FROM busybox:1.35.0-uclibc@sha256:e5877866756a3714cd11309f0b34e7c2c62406fdbfcae39c96beabb5dd4005a7
# Pinned revision, checked against its sha256 while building.
ADD --chmod=0644 --checksum=sha256:74a4da8c9fdbcd15bd1f6d01d621410d31c6fc00986f5eb687824e7b93d7a9db \
    https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF/resolve/9217f5db79a29953eb74d5343926648285ec7e67/qwen2.5-0.5b-instruct-q4_k_m.gguf \
    /model/qwen2.5-0.5b-instruct-q4_k_m.gguf
