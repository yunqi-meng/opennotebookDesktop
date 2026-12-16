# bge-small-zh-v1.5

- Original model [BAAI/bge-small-zh-v1.5](https://huggingface.co/BAAI/bge-small-zh-v1.5), MIT. See [LICENSE](LICENSE).
- ONNX conversion and tokenizer from [Xenova/bge-small-zh-v1.5](https://huggingface.co/Xenova/bge-small-zh-v1.5/tree/75c43b069aac4d136ba6bc1122f995fedcfd2781). The original file onnx/model_quantized.onnx is stored here alongside tokenizer.json. Both are unmodified.
- The desktop loader verifies both files by SHA-256 before use. Preserve this directory when distributing the portable application.
- CPU inference, 512-dimensional normalized CLS vectors. Long inputs use token-weighted pooling across windows.
