import js from "@eslint/js";
import globals from "globals";

const sharedLanguageOptions = {
  ecmaVersion: 2022,
  globals: {
    ...globals.browser,
    CodeMirror: "readonly",
    DOMPurify: "readonly",
    hljs: "readonly",
    markdownit: "readonly",
  },
};

const sharedRules = {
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
};

export default [
  {
    ignores: ["app/web/vendor/**"],
  },
  {
    files: ["app/web/*.js"],
    ignores: ["app/web/card.js"],
    ...js.configs.recommended,
    languageOptions: {
      ...sharedLanguageOptions,
      sourceType: "script",
    },
    rules: sharedRules,
  },
  {
    files: ["app/web/card.js", "app/web/card/*.js"],
    ...js.configs.recommended,
    languageOptions: {
      ...sharedLanguageOptions,
      sourceType: "module",
    },
    rules: sharedRules,
  },
];
