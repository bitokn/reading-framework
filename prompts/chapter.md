{system_voice}

---

## Task: Write Chapter {chapter_number} of {total_chapters}

### Mini-Book Context
- **Book Title:** {book_title}
- **Subtitle:** {book_subtitle}
- **Topic Focus:** {topic_notes}

### Full Table of Contents (for scope & pacing — stay in your chapter's lane)
{toc_block}

### Continuity From Previous Chapter
{previous_context}

### Brief for Chapter {chapter_number}: {chapter_title}
- **Guiding Question:** {guiding_question}
- **Key Beats to Cover:**
{key_beats_block}
- **Continuity Note:** {continuity_note}

### Primary Sources for This Chapter
{sources_block}

---

### Writing Instructions
1. Output **clean Markdown prose** only (no JSON, no outer code fences).
2. Do **not** include the chapter title `#` heading at the very top (the reader UI renders the chapter header); you may use `##` subheadings sparingly if natural pauses improve readability.
3. Aim for roughly **1,100–1,800 words** (adjust naturally to the depth of the sources—never pad with fluff).
4. Keep the reading flow smooth and book-like: **no inline `[Source, §Section]` tags**.
5. End the chapter with a subtle horizontal rule (`---`) followed by a compact, understated italicized note listing the source titles this chapter drew from (e.g., `*Drawn from: Title A; Title B.*`).
6. Stay faithful to the sources, weave in human motives and cause-and-effect, and hand off smoothly toward the next chapter without spoiling it.
