/** Tailwind content/config for the adopted course-platform shell.
 *
 * Mirrors the inline `tailwind.config` that used to ship in
 * `course_platform_templates/base.html` for the runtime Play CDN compiler,
 * so the pre-built stylesheet compiles exactly the utilities the shell used:
 * dark mode via `body.dark-mode`, no preflight (the shell brings its own
 * base), Inter-first sans stack, and the `shadow-subtle` token.
 *
 * Content paths cover every template the shell can render: the adopted shell
 * itself plus the site override that extends it
 * (`templates/community_base/public/base.html`).
 *
 * Rebuilt with pinned Tailwind CSS 3.4.x via
 * `scripts/build_course_platform_tailwind.py`
 * (`make course-platform-css`). Do not edit the built output by hand.
 */
module.exports = {
  darkMode: ["class", "body.dark-mode"],
  corePlugins: {
    preflight: false,
  },
  content: [
    "./course_platform_templates/**/*.html",
    "./templates/community_base/public/base.html",
  ],
  theme: {
    extend: {
      fontFamily: {
        sans: [
          "Inter",
          "ui-sans-serif",
          "system-ui",
          "-apple-system",
          "BlinkMacSystemFont",
          "Segoe UI",
          "sans-serif",
        ],
      },
      boxShadow: {
        subtle: "0 1px 2px rgba(15, 23, 42, 0.06)",
      },
    },
  },
};
