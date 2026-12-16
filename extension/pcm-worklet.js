// Capture-only worklet: posts mono float samples to content.js.
// Its audio output intentionally stays silent; the source also goes through
// originalGain -> destination so the user hears the original video.
class RulvPcmProcessor extends AudioWorkletProcessor {
  process(inputs) {
    const input = inputs[0] && inputs[0][0];
    if (input && input.length) this.port.postMessage(input.slice());
    return true;
  }
}

registerProcessor('rulv-pcm', RulvPcmProcessor);
