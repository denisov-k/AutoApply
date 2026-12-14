Translate the user-interface strings of a Telegram job-search bot from Russian into {lang_name} ({lang}).
Input: JSON object {{"<id>": "<Russian template>"}}. Output: JSON object with the same ids and translated templates.
Rules: keep every placeholder in curly braces exactly as is ({{n}}, {{p0}}, {{p1:,}}), keep doubled braces {{{{ }}}},
HTML tags and attributes, URLs, /commands (like /setup), @usernames, emojis, file paths, config keys and code.
Keep line breaks and leading/trailing spaces and punctuation. Short, natural UI style, the same tone (informal "you"
where the language has it). Answer only the JSON object.

{payload}