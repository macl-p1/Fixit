"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useState, type FormEvent } from "react";

import { Icon } from "@/components/Icon";
import { ApiError, fieldErrors } from "@/lib/api/client";
import { safeNext } from "@/lib/links";
import { useLogin, useRegister } from "@/lib/queries";

type Mode = "login" | "register";

/** Login and register: the wireframe's Login screen (both modes). */
export function AuthForm({ mode }: { mode: Mode }) {
  const isLogin = mode === "login";
  const router = useRouter();
  const params = useSearchParams();
  const next = safeNext(params.get("next"));
  // Private beta: the one-time token from an invitation link (/register?invite=...).
  const invite = params.get("invite") ?? undefined;
  const login = useLogin();
  const register = useRegister();
  const pending = login.isPending || register.isPending;

  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [firstName, setFirstName] = useState("");
  const [lastName, setLastName] = useState("");
  const [errors, setErrors] = useState<{
    email?: string;
    password?: string;
    form?: string;
    rateLimited?: boolean;
  }>({});

  async function onSubmit(event: FormEvent) {
    event.preventDefault();
    setErrors({});
    try {
      if (isLogin) await login.mutateAsync({ email, password });
      else
        await register.mutateAsync({
          email,
          password,
          first_name: firstName.trim(),
          last_name: lastName.trim(),
          ...(invite ? { invite } : {}),
        });
      router.replace(isLogin ? next : "/");
    } catch (error) {
      if (!(error instanceof ApiError)) {
        setErrors({ form: "Something went wrong. Try again." });
      } else if (error.status === 429) {
        setErrors({ rateLimited: true });
      } else {
        const fields = fieldErrors(error.body);
        if (isLogin && (error.status === 400 || error.status === 401 || error.status === 403)) {
          setErrors({ password: "Email or password is incorrect." });
        } else {
          setErrors({
            email: fields.email,
            password: fields.password,
            form: fields.email || fields.password ? undefined : error.message,
          });
        }
      }
    }
  }

  const emailTaken = !isLogin && !!errors.email && /already exists/i.test(errors.email);
  const otherHref = (isLogin ? "/register" : "/login") + (next !== "/" ? `?next=${encodeURIComponent(next)}` : "");

  return (
    <div style={{ display: "flex", flexWrap: "wrap", minHeight: "100vh", padding: 20, gap: 20, boxSizing: "border-box" }}>
      <div
        className="bf-brand-panel bf-brand-panel-fresh"
        style={{ flex: "1 1 460px", padding: 40, display: "flex", flexDirection: "column", justifyContent: "space-between", gap: 40 }}
      >
        <div style={{ display: "flex", gap: 10, alignItems: "center", font: "500 17px/1 var(--font-display)" }}>
          <span style={{ width: 26, height: 26, borderRadius: 8, background: "#ffffff", color: "#000000", display: "grid", placeItems: "center" }}>
            <Icon name="bolt" size={14} />
          </span>
          BuildFix AI
        </div>
        <div>
          <div style={{ font: "500 52px/1 var(--font-display)", letterSpacing: "-2.6px", maxWidth: 560 }}>
            Failed build in, reviewed-ready fix out.
          </div>
          <p style={{ margin: "16px 0 0", fontSize: 16, lineHeight: 1.5, maxWidth: 480 }}>
            BuildFix reads your failing GitHub Actions run, writes a small patch, proves it in a sandbox, and opens a
            pull request for you to review. It never merges.
          </p>
        </div>
        <div style={{ display: "flex", flexWrap: "wrap", gap: 10, font: "500 13px/1.3 var(--font-mono)" }}>
          <span style={{ padding: "8px 12px", borderRadius: 999, background: "rgba(255,255,255,.45)" }}>Without fix: 4 of 4 failed</span>
          <span style={{ padding: "8px 12px", borderRadius: 999, background: "rgba(255,255,255,.45)" }}>With fix: 4 of 4 passed</span>
          <span style={{ padding: "8px 12px", borderRadius: 999, background: "rgba(255,255,255,.45)" }}>~50 s push → PR</span>
        </div>
      </div>
      <div style={{ flex: "1 1 420px", display: "grid", placeItems: "center", padding: "24px 0" }}>
        <form className="bf-card" style={{ width: "100%", maxWidth: 420, display: "grid", gap: 16, padding: 32 }} onSubmit={onSubmit} noValidate>
          <div style={{ display: "grid", gap: 6 }}>
            <h1 className="bf-title">{isLogin ? "Log in" : "Create your account"}</h1>
            <p className="bf-cap" style={{ margin: 0 }}>
              {isLogin
                ? "You'll return to the page you were trying to reach."
                : "Then install the GitHub App and connect a repository."}
            </p>
          </div>
          {errors.rateLimited ? (
            <div className="bf-banner bf-banner-warning" role="alert">
              <Icon name="alert" size={18} />
              <div className="bf-cap" style={{ color: "var(--ink)" }}>Too many attempts. Try again in a minute.</div>
            </div>
          ) : null}
          {errors.form ? (
            <div className="bf-banner bf-banner-danger" role="alert">
              <Icon name="x" size={18} />
              <div className="bf-cap" style={{ color: "var(--ink)" }}>{errors.form}</div>
            </div>
          ) : null}
          {!isLogin ? (
            <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12 }}>
              <label className="bf-field">
                <span className="bf-label">
                  First name <span className="bf-muted">(optional)</span>
                </span>
                <input className="bf-input" autoComplete="given-name" value={firstName} onChange={(e) => setFirstName(e.target.value)} maxLength={150} />
              </label>
              <label className="bf-field">
                <span className="bf-label">
                  Last name <span className="bf-muted">(optional)</span>
                </span>
                <input className="bf-input" autoComplete="family-name" value={lastName} onChange={(e) => setLastName(e.target.value)} maxLength={150} />
              </label>
            </div>
          ) : null}
          <label className="bf-field">
            <span className="bf-label">Email</span>
            <input
              className="bf-input"
              type="email"
              name="email"
              required
              autoComplete="email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              aria-invalid={errors.email ? "true" : "false"}
            />
            {errors.email ? (
              <span className="bf-error">
                <Icon name="x" size={13} />
                {emailTaken ? (
                  <>
                    An account with this email already exists.{" "}
                    <Link className="bf-link" href={otherHref}>Log in instead</Link>
                  </>
                ) : (
                  errors.email
                )}
              </span>
            ) : null}
          </label>
          <label className="bf-field">
            <span className="bf-label">Password</span>
            <input
              className="bf-input"
              type="password"
              name="password"
              required
              autoComplete={isLogin ? "current-password" : "new-password"}
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              aria-invalid={errors.password ? "true" : "false"}
            />
            {errors.password ? (
              <span className="bf-error">
                <Icon name="x" size={13} />
                {errors.password}
              </span>
            ) : null}
          </label>
          <button
            className="bf-btn bf-btn-primary bf-btn-lg"
            type="submit"
            disabled={pending}
            aria-busy={pending}
            style={{ width: "100%", boxSizing: "border-box" }}
          >
            {pending ? <span className="bf-spin" aria-hidden="true" /> : null}
            {isLogin ? "Log in" : "Create account"}
          </button>
          <p className="bf-cap" style={{ margin: 0, textAlign: "center" }}>
            {isLogin ? "New to BuildFix? " : "Already have an account? "}
            <Link className="bf-link" href={otherHref}>
              {isLogin ? "Create an account" : "Log in"}
            </Link>
          </p>
        </form>
      </div>
    </div>
  );
}
