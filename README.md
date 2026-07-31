# BB-archiver

ESPRIT Complete Downloader - Download and archive Blackboard course content with faithful HTML reproduction.

## Features

- Downloads course materials from Blackboard (cours / exams / rendu evrything really as long as the pages are accessible to the user)
- Embeds images inline as base64 (fixes missing images in saved HTML)
- Diagnoses every URL in the body and reports status (gets the icons for links , it looks cute)
- Faithful HTML reproduction (keeps all inline styles, fonts, colours)
- next/previous page buttons and navigation between courses and classes , working :D
- proper html indexing , makes you feel like you're actually using BB
- you can add as many classes as you want , it stacks 
- you can save quizes with  get_quiz.py


## Setup
just donwload than extract or clone the repo than run the following commands : 

**Using uv:**
```bash
uv sync 
uv run backup.py

```

**Using pip:**
```bash
pip install -r requirements.txt
python backup.py
```

## Configuration

you can edit `config.json` to configure your Blackboard credentials and download preferences. or it will just ask for them when you run backup.py

## Contact

if anything feel free to contact me on discord lain456 ,
i hope you like this project :>
