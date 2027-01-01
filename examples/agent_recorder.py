"""A deterministic, SDK-free host using explicit local execution and replay.

Run with evidattice 0.6.0 installed. No API key or network service is used.
Use the native MCP/OpenAI recipes in docs/easy-integration.md for those clients.
"""
import argparse
import json
from pathlib import Path

from evidattice import AgentRecorder, assert_evidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, help='Recording file or directory path (parent must exist)')
    parser.add_argument('--disabled', action='store_true', help='Run the same host without a recording')
    args = parser.parse_args()
    messages = [{'role': 'user', 'content': 'Echo alpha'}]
    with AgentRecorder(None if args.disabled else args.output) as recorder:
        conversation = recorder.conversation('example')
        with conversation.turn('Echo alpha'):
            with conversation.model_call({'messages': messages}) as call:
                # A real HTTP host sends this payload here and passes its exposed JSON to done.
                response = {'name': 'echo', 'arguments': {'text': 'alpha'}}
                call.done(response)
            selected = call.choice(response['name'], response['arguments'])
            with selected.run(local=True) as attempt:
                result = attempt.call(lambda text: text, **response['arguments'])
            messages.append(attempt.answer({'role': 'tool', 'content': result}, key='answer-1'))
        with conversation.turn('Continue'):
            with conversation.model_call({'messages': messages}, message_keys=[None, 'answer-1']) as call:
                call.done({'content': result})
        conversation.close()
    if not args.disabled:
        assert_evidence(recorder)
    print(json.dumps({
        'answer': result,
        'recording': None if args.disabled else str(Path(recorder.path).resolve()),
    }))


if __name__ == '__main__':
    main()
