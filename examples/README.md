# Ask a question about the local model service

This example answers from four reviewed passages in the [gateway guide](../modules/gateway/README.md).
They cover signing-key freshness, the stream deadline, the shared budget window and
reservations after cancellation. The application sends those passages and your question to
the model. It accepts a single passage letter after trimming surrounding whitespace.
The application supplies the quote and section link. Any other complete text, including
`NONE` or multiple letters, produces an abstention. A valid selection proves where the
words came from. Check that they actually answer the question.

## Run the example

Start the [local model service](../modules/gateway/README.md#run-a-local-model-service)
with an approved alias and a matching test workload. Use only a trusted local listener
and synthetic data. The service uses plain HTTP on IPv4 loopback. Supply the short-lived
workload token to the example process through `MODEL_WORKLOAD_TOKEN`. Keep it out of
command arguments and files. From the repository root with Python 3.11 or newer, set
`MODEL_PORT` to the port from the service's listening event and use your approved alias.

```sh
printf '%s\n' 'When is a cancelled reservation released?' | python -m examples.guide "$MODEL_PORT" summary
```

In PowerShell, pipe the same question to the command.

```powershell
'When is a cancelled reservation released?' | python -m examples.guide $env:MODEL_PORT summary
```

The example reads one UTF-8 question from standard input until EOF, up to 2048 bytes
including the final newline. Exit 0 prints a JSON object with `status` set to `selected`,
the exact quote with line wrapping removed, its repository-relative `source` and the
gateway's `trace_id`. Exit 3 prints only `status` set to `abstained` and the trace ID.
Exit 1 reports an input, service or protocol error on standard error. A truncated
generation is an error even if the partial text looks like a passage letter.

## Use the Python client

```python
import os
from examples.guide import ask

answer = ask(int(os.environ["MODEL_PORT"]), "summary", os.environ["MODEL_WORKLOAD_TOKEN"],
             "How long is the overall stream deadline?")
print(answer)
```

For another application, [`complete(port, alias, token, system, question)`](model_client.py)
returns the model text and trace ID or raises `ClientError`. Treat the text as untrusted.
The client sends one ordinary request to `/v1/chat/completions`, with a 60-second socket
timeout per operation and a 256 KiB body limit in either direction. It does not follow
redirects or retry requests. A request may already have consumed quota. Common refusals
include `request_limit`, `token_limit` and `provider_rate_limited`.

The example includes only public guide text. It reads no document paths at runtime,
has no retrieval service and calls no MCP tools. To change the approved collection,
edit [the passages](guide.py) and run the checks below. They compare each quotation
with the cited section and exercise the CLI through the local gateway with a controlled
provider. They do not measure a model's ability to select the relevant passage.

```sh
python -m unittest discover -s tests -p guide_test.py -v
```
