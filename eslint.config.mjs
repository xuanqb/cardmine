import js from "@eslint/js";
import globals from "globals";

export default [
  {
    ignores: ["app/web/vendor/**"],
  },
  {
    files: ["app/web/*.js"],
    ...js.configs.recommended,
    languageOptions: {
      ecmaVersion: 2022,
      sourceType: "script",
      globals: {
        ...globals.browser,
        CodeMirror: "readonly",
        DOMPurify: "readonly",
        hljs: "readonly",
        markdownit: "readonly",
      },
    },
    rules: {
      ...js.configs.recommended.rules,
      eqeqeq: ["error", "always", { null: "ignore" }],
      "no-redeclare": "error",
      "no-shadow": "warn",
      "no-unused-vars": [
        "error",
        {
          args: "after-used",
          argsIgnorePattern: "^_",
          caughtErrors: "none",
          varsIgnorePattern: "^_",
        },
      ],
    },
  },
];
