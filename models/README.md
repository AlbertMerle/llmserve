# models/

Drop your `.gguf` files in this folder.

```bash
cp /path/to/model.gguf ~/llmserve/models/
# or symlink to save disk:
ln -s /path/to/model.gguf ~/llmserve/models/
```

Then run `llmserve` — it will list every `.gguf` it finds here.
