{system_voice}

---

## Task: Design the Mini-Book Outline

The reader wants a cohesive mini-book on the topic below, built from their curated source collection.

### Topic
**Title / Subject:** {topic_title}
**Reader's Note / Focus (optional):** {topic_notes}

### Available Sources
Below are the source IDs, titles, and excerpts/contents of the reader's compiled materials.

{sources_block}

---

### Outline Requirements
1. Choose a compelling, book-worthy `title` and `subtitle`.
2. Write a short `introduction` (1–2 crisp paragraphs) that sets the stage and invites the reader in.
3. Plan **3 to 6 chapters** (scale the count honestly to the richness of the provided sources—do not pad thin sources into long books, and do not cram rich sources into 2 chapters).
4. Each chapter must have:
   - `number`: 1-based integer (`1`, `2`, ...)
   - `title`: an evocative, clear chapter title (no "Chapter 1:" prefix)
   - `guiding_question`: the central tension or historical question this chapter illuminates
   - `key_beats`: 3–6 concrete historical beats, figures, or turning points drawn from the sources
   - `source_ids`: list of source IDs from the Available Sources above that this chapter primarily draws on (every chapter must reference at least one valid source ID)
   - `continuity_note`: how this chapter connects from the previous chapter and hands off to the next
5. Ensure the chapters form a true narrative and intellectual arc—not disconnected encyclopedia summaries.
6. Return valid JSON matching the required schema.
