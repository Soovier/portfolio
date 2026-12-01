"""V12 audio: speed voice 1.2x (pitch kept), find every AI 'huss', replace with the real huss clips,
mix music low underneath, and write timeline.json for the town renderer.
usage: python3 build_audio.py voice.mp3 music.mp3 story.txt outdir
"""
import sys, os, re, json, subprocess, difflib
import numpy as np, soundfile as sf

MODELS = os.environ.get('V12_MODELS', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'models'))
SR = 48000
voice_in, music_in, story_in, out = sys.argv[1:5]
os.makedirs(out, exist_ok=True)
HERE = os.path.dirname(os.path.abspath(__file__))

def ff(*a):
    subprocess.run(['ffmpeg', '-y', '-loglevel', 'error', *a], check=True)

# 1. speed up without pitch change (guide says 1.2x; 1.07 keeps Stephen's 1:45 length)
TEMPO = float(os.environ.get('V12_TEMPO', '1.07'))
ff('-i', voice_in, '-af', f'atempo={TEMPO}', '-ar', str(SR), '-ac', '1', f'{out}/voice_fast.wav')
v, _ = sf.read(f'{out}/voice_fast.wav', dtype='float32')

# 2. VAD islands + whisper
import sherpa_onnx
v16 = subprocess.run(['ffmpeg', '-loglevel', 'error', '-i', f'{out}/voice_fast.wav', '-ar', '16000', '-ac', '1', '-f', 'f32le', '-'], capture_output=True, check=True).stdout
a16 = np.frombuffer(v16, np.float32)
cfg = sherpa_onnx.VadModelConfig()
cfg.silero_vad.model = f'{MODELS}/silero_vad.onnx'
cfg.silero_vad.min_silence_duration = 0.12
cfg.silero_vad.min_speech_duration = 0.08
cfg.silero_vad.threshold = 0.45
cfg.sample_rate = 16000
vad = sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=200)
ws = cfg.silero_vad.window_size
for i in range(0, len(a16) - ws, ws):
    vad.accept_waveform(a16[i:i + ws])
vad.flush()
isl = []
while not vad.empty():
    s = vad.front
    isl.append([s.start / 16000, (s.start + len(s.samples)) / 16000, np.array(s.samples)])
    vad.pop()
W = f'{MODELS}/sherpa-onnx-whisper-small.en'
rec = sherpa_onnx.OfflineRecognizer.from_whisper(encoder=f'{W}/small.en-encoder.int8.onnx', decoder=f'{W}/small.en-decoder.int8.onnx', tokens=f'{W}/small.en-tokens.txt', language='en', task='transcribe', num_threads=8)
for it in isl:
    st = rec.create_stream(); pad = np.zeros(int(0.3 * 16000), np.float32)
    st.accept_waveform(16000, np.concatenate([pad, it[2], pad])); rec.decode_stream(st)
    it.append(st.result.text.strip())
for it in isl:
    print(f'{it[0]:7.2f} {it[1]:7.2f}  {it[3]}')

# 3. align islands to script lines (monotonic DP, groups up to 3 either way)
lines = [l.strip() for l in open(story_in) if l.strip()]
HUSSW = {'huss', 'hus', 'hush', 'hoss', 'haas', 'huh', 'hass', 'whos', 'whose', 'who', 'us', 'hes', 'house', 'husk', 'hasn', 'hu', 'ha'}
def norm(t, hussy=False):
    w = re.sub(r"[^a-z0-9' ]", ' ', t.lower().replace('-', ' ')).replace("'", '').split()
    return ['huss' if (x in HUSSW and hussy) or x.startswith('hus') else x for x in w]
LW = [norm(l, True) for l in lines]
IW = [norm(i[3], True) for i in isl]
def sim(a, b):
    if not a and not b: return 1
    return difflib.SequenceMatcher(None, a, b).ratio()
NI, NL = len(isl), len(lines)
NEG = -1e9
D = np.full((NI + 1, NL + 1), NEG); D[0, 0] = 0; BK = {}
for i in range(NI + 1):
    for j in range(NL + 1):
        if D[i, j] == NEG: continue
        for di in range(0, 4):
            for dj in range(0, 4):
                if di == 0 and dj == 0: continue
                if di > 1 and dj > 1: continue
                i2, j2 = i + di, j + dj
                if i2 > NI or j2 > NL: continue
                if dj == 0:  # drop a noise island
                    sc = -0.6 * di
                elif di == 0:  # line with no island (missed)
                    sc = -1.2 * dj
                else:
                    a = sum(IW[i:i2], []); b = sum(LW[j:j2], [])
                    sc = sim(a, b) * (len(b) + 1) - 0.15 * (di + dj - 2)
                if D[i, j] + sc > D[i2, j2]:
                    D[i2, j2] = D[i, j] + sc; BK[(i2, j2)] = (i, j)
path = []; cur = (NI, NL)
while cur != (0, 0):
    prev = BK[cur]; path.append((prev, cur)); cur = prev
path.reverse()
L = [None] * NL  # per line: (start, end) in voice_fast time
for (i, j), (i2, j2) in path:
    if j2 == j: continue
    if i2 == i:
        for k in range(j, j2): L[k] = None
        continue
    s, e = isl[i][0], isl[i2 - 1][1]
    if j2 - j == 1:
        L[j] = [s, e]
    else:  # one island holds several lines: split by characters
        ch = [len(lines[k]) for k in range(j, j2)]; tot = sum(ch); x = s
        for n, k in enumerate(range(j, j2)):
            d = (e - s) * ch[n] / tot; L[k] = [x, x + d]; x += d
for k in range(NL):
    if L[k] is None:
        print('WARN line without island:', k, lines[k])
        p = L[k - 1][1] if k else 0
        L[k] = [p + 0.05, p + 0.4]
print('\nALIGN')
for k in range(NL): print(f'{L[k][0]:7.2f} {L[k][1]:7.2f}  {lines[k]}')

# 4. rebuild voice track: remove AI huss, drop real huss clip in place
hs, _ = sf.read(os.path.join(HERE, 'huss_single.wav'), dtype='float32')
ht, _ = sf.read(os.path.join(HERE, 'huss_triple.wav'), dtype='float32')
TRIPLE_ON = [0.03, 0.24, 0.43]
outv = []; t_out = 0.0; cursor = 0.0
events = []  # (kind, line, start_out, end_out)
GAP = 0.08
for k, line in enumerate(lines):
    s, e = L[k]
    is_h = line.lower().startswith('huss')
    if not is_h:
        # copy voice from cursor up to end of this line
        seg = v[int(cursor * SR):int(e * SR)]
        start_out = t_out + (s - cursor)
        outv.append(seg); t_out += len(seg) / SR; cursor = e
        events.append(('line', k, start_out, t_out))
    else:
        clip = ht if 'huss, huss' in line.lower() else hs
        # silence before the AI huss stays; AI huss [s-0.03, e+0.03] is removed
        # cut the whole gap between the lines around it, so no AI 'huss' residue survives
        cut_s = max(cursor + 0.08, s - 0.03)
        cut_e = (L[k + 1][0] - 0.08) if k + 1 < NL else max(e + 0.03, len(v) / SR)
        cut_e = max(cut_e, e + 0.03) if k + 1 >= NL else max(cut_e, cut_s + 0.05)
        seg = v[int(cursor * SR):int(cut_s * SR)]
        outv.append(seg); t_out += len(seg) / SR
        gap = cut_e - cut_s
        need = len(clip) / SR + 2 * GAP
        room = max(gap, need)
        buf = np.zeros(int(room * SR), np.float32)
        off = int(GAP * SR) if gap <= need else int(((room - len(clip) / SR) / 2) * SR)
        buf[off:off + len(clip)] += clip * 1.0
        hstart = t_out + off / SR
        outv.append(buf); t_out += room; cursor = cut_e
        events.append(('huss3' if clip is ht else 'huss', k, hstart, hstart + len(clip) / SR))
tail = v[int(cursor * SR):]
outv.append(tail); t_out += len(tail) / SR
outv.append(np.zeros(int(1.2 * SR), np.float32)); t_out += 1.2
voice = np.concatenate(outv)
sf.write(f'{out}/voice_huss.wav', voice, SR)
total = len(voice) / SR
print('\nTOTAL', round(total, 2))

# 5. mix: voice -16 LUFS, music ~20% (well under), fade out at end
ff('-i', f'{out}/voice_huss.wav', '-af', 'loudnorm=I=-15:TP=-1.5:LRA=7', '-ar', str(SR), f'{out}/voice_n.wav')
ff('-i', music_in, '-af', 'loudnorm=I=-31:TP=-6', '-ar', str(SR), '-ac', '2', f'{out}/music_n.wav')
ff('-i', f'{out}/voice_n.wav', '-i', f'{out}/music_n.wav', '-filter_complex',
   f'[1:a]atrim=0:{total},afade=t=out:st={total - 1.5}:d=1.5[m];[0:a]pan=stereo|c0=c0|c1=c0,asplit=2[vo][vsc];'
   f'[m][vsc]sidechaincompress=threshold=0.03:ratio=3:attack=20:release=300[md];[vo][md]amix=inputs=2:normalize=0:duration=first,alimiter=limit=0.95',
   '-ar', str(SR), '-c:a', 'pcm_s16le', f'{out}/final_audio.wav')

# 6. timeline
TL = {'lines': [], 'husses': [], 'end': total}
ev = {e[1]: e for e in events}
for k, line in enumerate(lines):
    kind, _, s, e = ev[k]
    if kind == 'line':
        words = line.split(); ch = [len(w) + 1 for w in words]; tot = sum(ch); x = s; dur = e - s
        W_ = []
        for w, c in zip(words, ch): W_.append({'w': w, 's': round(x, 3)}); x += dur * c / tot
        TL['lines'].append({'s': round(s - 0.05, 3), 'kind': 'line', 'text': line, 'words': W_, 'capEnd': round(e + 0.25, 3)})
    else:
        TL['lines'].append({'s': round(s - 0.02, 3), 'kind': 'huss', 'text': line})
        if kind == 'huss3':
            for o in TRIPLE_ON: TL['husses'].append({'s': round(s + o, 3), 'e': round(s + o + 0.21 if o < 0.4 else s + 0.75, 3)})
        else:
            TL['husses'].append({'s': round(s, 3), 'e': round(s + 0.55, 3)})
json.dump(TL, open(f'{out}/timeline.json', 'w'), indent=1)
print('wrote', out)
