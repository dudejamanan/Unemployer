from pathlib import Path


def _time(seconds):
    ticks = round(max(0, seconds) * 100)
    hours, rest = divmod(ticks, 360000)
    minutes, rest = divmod(rest, 6000)
    seconds, fraction = divmod(rest, 100)
    return f'{hours}:{minutes:02}:{seconds:02}.{fraction:02}'


def _ass_colour(value):
    """#RRGGBB as the &H00BBGGRR& form subtitles use."""
    value = value.lstrip('#')
    return f'&H00{value[4:6]}{value[2:4]}{value[0:2]}&'.upper()


def write_captions(timestamps, path: Path, settings):
    cfg = settings['captions']
    header = f'''[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{cfg['font']},{cfg['font_size']},&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,{cfg['outline']},0,2,{cfg['margin_side']},{cfg['margin_side']},{cfg['margin_bottom']},1
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
'''
    groups, group = [], []
    for item in timestamps:
        if group and (len(group) >= cfg['max_words'] or str(group[-1]['word'])[-1:] in '.?!:' or item['start']-group[-1]['end'] > cfg['max_gap_seconds']):
            groups.append(group)
            group = []
        group.append(item)
    if group:
        groups.append(group)
    def clean(item):
        word = str(item['word']).replace('\\', '').replace('{', '').replace('}', '').replace('\n', ' ')
        return word.upper() if cfg['uppercase'] else word

    lines = []
    for number, group in enumerate(groups):
        words = [clean(item) for item in group]
        # Hold a finished caption until the next begins, so short pauses do not flicker.
        end = group[-1]['end']
        if number + 1 < len(groups):
            end = max(end, min(groups[number + 1][0]['start'], end + cfg['max_gap_seconds']))
        if not cfg.get('highlight_words'):
            lines.append(f"Dialogue: 0,{_time(group[0]['start'])},{_time(end)},Default,,0,0,0,,{' '.join(words)}\n")
            continue
        colour = _ass_colour(cfg.get('accent', '#79efbc'))
        for index, item in enumerate(group):
            until = group[index + 1]['start'] if index + 1 < len(group) else end
            if until <= item['start']:
                continue
            text = ' '.join(r'{\1c' + colour + '}' + word + r'{\1c&H00FFFFFF&}' if i == index else word
                            for i, word in enumerate(words))
            if index == 0:  # A quick pop marks each new phrase.
                text = r'{\fscx84\fscy84\t(0,90,\fscx100\fscy100)}' + text
            lines.append(f"Dialogue: 0,{_time(item['start'])},{_time(until)},Default,,0,0,0,,{text}\n")
    path.write_text(header + ''.join(lines), encoding='utf-8')
    return path
