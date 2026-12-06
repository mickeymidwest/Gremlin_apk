package com.gremlin.app.local

/** Shared tone/personality tactics. Used by the global mood switch and by the
 *  per-girl dropdown in the persona editor (where an empty value inherits). */
object PrivateTactics {
    val list = listOf(
        "Bold" to "Fearless, daring, and assertive in taking initiative.",
        "Sharp" to "Intelligent and quick-witted, or having a cutting edge.",
        "Warm" to "Friendly and kind, or having a high temperature.",
        "Cool" to "Calm and fashionable, or slightly cold.",
        "Bright" to "Smart and cheerful, or giving off strong light.",
        "Hard" to "Tough and strict, or solid and firm to the touch.",
        "Soft" to "Gentle and sympathetic, or easy to press or bend.",
        "Light" to "Carefree and cheerful, or not heavy / full of brightness.",
        "Candid" to "Honest and direct in how someone speaks.",
        "Stoic" to "Calm and unemotional during difficulty or pain.",
        "Witty" to "Quick, clever, and funny in conversation.",
        "Stubborn" to "Firm in holding an opinion or refusing to change.",
        "Generous" to "Willing to give time, help, or money freely.",
        "Cautious" to "Careful to avoid danger or mistakes.",
        "Charming" to "Pleasant, likable, and easy to be around.",
        "Restless" to "Impatient, fidgety, or eager for change.",
        "Psychotic" to "Unhinged, erratic, intensely obsessive, and unpredictable.",
        "Manipulative" to "Calculating, subtly steering emotions and choices to get her way."
    )

    fun note(name: String): String =
        list.firstOrNull { it.first.equals(name.trim(), ignoreCase = true) }?.second.orEmpty()

    /** Dropdown entries: empty = inherit the global mood. */
    fun labels(current: String): List<String> {
        val inherited = if (current.isBlank()) "Tone/personality: (inherit global)" else "Tone/personality: (inherit global)"
        return listOf(inherited) + list.map { (name, desc) -> "$name — $desc" }
    }

    fun indexOf(current: String): Int =
        if (current.isBlank()) 0 else list.indexOfFirst { it.first.equals(current.trim(), ignoreCase = true) } + 1

    fun nameAt(position: Int): String = if (position <= 0) "" else list.getOrNull(position - 1)?.first.orEmpty()
}
