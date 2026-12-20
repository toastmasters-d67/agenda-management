"""pathway_roles_and_education

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-10 00:00:00.000000

The October 2025 Pathways enhancements. They apply to the six current paths
(DL, EH, MS, PI, PM, VC), not to the legacy ones, so the app applies both
lists below to every path that isn't marked legacy.

- Education Series presentations (10'-15') count in Levels 3-5: one from The
  Successful Club Series at each of Levels 3, 4 and 5, plus one from The Better
  Speaker Series at Level 4 and one from The Leadership Excellence Series at
  Level 5. They are stored as projects with `series` set ('SCS', 'BSS',
  'LES'; '' for an ordinary Pathways project), so an agenda picks, prints and
  renames them like any project. `pathway_education` lists, per level, the
  presentations that count there.
- `pathway_level_roles`: the meeting roles each level requires. One row is one
  requirement — serve `times` times in one of `options` ([{en, zh}, …]).

Sources (read 2026-12-10): toastmasters.org Pathways FAQ, "Pathways
Enhancements" Q9-Q12, and the Toastmasters Magazine article "Pathways
Additions Arrive" (October 2025). The FAQ names the Successful Club Series
options for each level; the Better Speaker and Leadership Excellence titles are
the series' published module titles (the series pages need a sign-in) and are
to be checked on 「Pathways 路徑管理」. Chinese names are this app's own.

Existing projects of the same name are left alone.
"""
import json
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = '0030'
down_revision: Union[str, None] = '0029'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DURATION = "10'-15'"

# (series, en, zh) in display order.
TALKS = [
    ('SCS', 'Creating the Best Club Climate', '營造最佳分會氛圍'),
    ('SCS', 'Meeting Roles and Responsibilities', '會議角色與職責'),
    ('SCS', 'Keeping the Commitment', '信守承諾'),
    ('SCS', 'Going Beyond Our Club', '走出分會'),
    ('SCS', 'Finding New Members for Your Club', '為分會招募新會員'),
    ('SCS', 'Closing the Sale', '促成入會'),
    ('SCS', 'How to Be a Distinguished Club', '如何成為傑出分會'),
    ('SCS', 'The Toastmasters Educational Program', '國際演講會教育計畫'),
    ('SCS', 'Moments of Truth', '關鍵時刻'),
    ('SCS', 'Evaluate to Motivate', '以講評激勵'),
    ('SCS', 'Mentoring', '指導'),
    ('BSS', 'Beginning Your Speech', '演講的開場'),
    ('BSS', 'Concluding Your Speech', '演講的結尾'),
    ('BSS', 'Take the Terror Out of Talk', '克服上台恐懼'),
    ('BSS', 'Impromptu Speaking', '即席演講技巧'),
    ('BSS', 'Selecting Your Topic', '選擇講題'),
    ('BSS', 'Know Your Audience', '了解你的聽眾'),
    ('BSS', 'Organizing Your Speech', '組織你的演講'),
    ('BSS', 'Creating an Introduction', '撰寫介紹詞'),
    ('BSS', 'Preparation and Practice', '準備與練習'),
    ('BSS', 'Using Body Language', '運用肢體語言'),
    ('LES', 'The Visionary Leader', '願景領導者'),
    ('LES', 'Developing a Mission', '建立使命'),
    ('LES', 'Values and Leadership', '價值觀與領導'),
    ('LES', 'Goal Setting and Planning', '目標設定與規劃'),
    ('LES', 'Delegate to Empower', '授權賦能'),
    ('LES', 'Building a Team', '建立團隊'),
    ('LES', 'Giving Effective Feedback', '給予有效回饋'),
    ('LES', 'The Leader as Coach', '領導者即教練'),
    ('LES', 'Motivating People', '激勵人心'),
    ('LES', 'Service and Leadership', '服務與領導'),
    ('LES', 'Resolving Conflict', '化解衝突'),
]

_BSS = [en for s, en, _ in TALKS if s == 'BSS']
_LES = [en for s, en, _ in TALKS if s == 'LES']

# level → presentations that count there (FAQ Q9).
EDUCATION = {
    3: ['Creating the Best Club Climate', 'Meeting Roles and Responsibilities',
        'Keeping the Commitment', 'Going Beyond Our Club'],
    4: ['Finding New Members for Your Club', 'Closing the Sale', 'How to Be a Distinguished Club',
        'The Toastmasters Educational Program'] + _BSS,
    5: ['Moments of Truth', 'Evaluate to Motivate', 'Mentoring'] + _LES,
}

R = {
    'tts':   ('Table Topics Speaker', '即席演講者'),
    'ev':    ('Evaluator', '個別講評員'),
    'timer': ('Timer', '計時員'),
    'ah':    ('Ah-Counter', '贅字記錄員'),
    'gram':  ('Grammarian', '語言講評員'),
    'ttm':   ('Topicsmaster', '即席問答主持人'),
    'tme':   ('Toastmaster of the Day', '總主持人'),
    'ge':    ('General Evaluator', '總講評員'),
    'imen':  ('Introductory Mentor', '入門導師'),
    'cmen':  ('Club Mentor', '分會導師'),
    'club':  ('A role unique to your club', '分會特有的非正式角色'),
}

# level → [(times, [role keys — any one of them])] (FAQ Q9).
ROLES = {
    1: [(1, ['tts']), (1, ['ev']), (1, ['timer', 'ah'])],
    2: [(1, ['gram']), (1, ['ttm']), (1, ['ev']), (1, ['tme', 'timer', 'ah'])],
    3: [(1, ['tme']), (1, ['ev']), (1, ['tts', 'ttm', 'imen'])],
    4: [(1, ['tme']), (1, ['ge']), (1, ['ev']), (1, ['tts', 'ttm', 'club'])],
    5: [(2, ['ge']), (2, ['tme']), (2, ['ev']),
        (1, ['tts', 'ttm', 'ah', 'timer', 'gram', 'cmen', 'club'])],
}


def upgrade() -> None:
    op.execute("ALTER TABLE pathway_projects ADD COLUMN series VARCHAR(8) NOT NULL DEFAULT ''")
    op.execute("""
        CREATE TABLE IF NOT EXISTS pathway_education (
            level      SMALLINT NOT NULL CHECK (level BETWEEN 1 AND 5),
            project_id INTEGER  NOT NULL REFERENCES pathway_projects(id) ON DELETE CASCADE,
            sort_order INTEGER  NOT NULL DEFAULT 0,
            PRIMARY KEY (level, project_id)
        )
    """)
    op.execute("""
        CREATE TABLE IF NOT EXISTS pathway_level_roles (
            id         SERIAL   PRIMARY KEY,
            level      SMALLINT NOT NULL CHECK (level BETWEEN 1 AND 5),
            sort_order INTEGER  NOT NULL DEFAULT 0,
            times      SMALLINT NOT NULL DEFAULT 1 CHECK (times BETWEEN 1 AND 9),
            options    JSONB    NOT NULL DEFAULT '[]'::jsonb
        )
    """)

    bind = op.get_bind()
    base = bind.execute(sa.text("SELECT COALESCE(MAX(sort_order), 0) + 1 FROM pathway_projects")).scalar()
    ids = {}
    for i, (series, en, zh) in enumerate(TALKS):
        bind.execute(
            sa.text("INSERT INTO pathway_projects (name_en, name_zh, duration, series, sort_order)"
                    " VALUES (:en, :zh, :d, :s, :o) ON CONFLICT (name_en) DO NOTHING"),
            {"en": en, "zh": zh, "d": DURATION, "s": series, "o": base + i},
        )
        ids[en] = bind.execute(sa.text("SELECT id FROM pathway_projects WHERE name_en = :en"),
                               {"en": en}).scalar()
    for level, names in EDUCATION.items():
        for j, name in enumerate(names):
            bind.execute(
                sa.text("INSERT INTO pathway_education (level, project_id, sort_order)"
                        " VALUES (:l, :p, :o) ON CONFLICT DO NOTHING"),
                {"l": level, "p": ids[name], "o": j},
            )
    for level, reqs in ROLES.items():
        for j, (times, keys) in enumerate(reqs):
            options = [{"en": R[k][0], "zh": R[k][1]} for k in keys]
            bind.execute(
                sa.text("INSERT INTO pathway_level_roles (level, sort_order, times, options)"
                        " VALUES (:l, :o, :t, CAST(:opts AS jsonb))"),
                {"l": level, "o": j, "t": times, "opts": json.dumps(options, ensure_ascii=False)},
            )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS pathway_level_roles")
    op.execute("DROP TABLE IF EXISTS pathway_education")
    op.execute("DELETE FROM pathway_projects WHERE series <> ''")
    op.execute("ALTER TABLE pathway_projects DROP COLUMN series")
