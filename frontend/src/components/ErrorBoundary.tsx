import { Component, type ErrorInfo, type ReactNode } from "react";

interface Props {
  children: ReactNode;
  fallbackTitle?: string;
  onReset?: () => void;
}

interface State {
  hasError: boolean;
  error: Error | null;
}

export class ErrorBoundary extends Component<Props, State> {
  public state: State = {
    hasError: false,
    error: null,
  };

  public static getDerivedStateFromError(error: Error): State {
    return { hasError: true, error };
  }

  public componentDidCatch(error: Error, errorInfo: ErrorInfo) {
    console.error("ErrorBoundary caught an error:", error, errorInfo);
  }

  private handleReset = () => {
    this.setState({ hasError: false, error: null });
    if (this.props.onReset) {
      this.props.onReset();
    }
  };

  public render() {
    if (this.state.hasError) {
      return (
        <div style={{ padding: 24, textAlign: "center", color: "var(--fg)" }}>
          <div style={{ fontSize: 32, marginBottom: 12 }}>⚠️</div>
          <h3 style={{ margin: "0 0 8px 0" }}>{this.props.fallbackTitle || "Something went wrong"}</h3>
          <p style={{ color: "var(--muted)", fontSize: 13, maxWidth: 450, margin: "0 auto 16px auto" }}>
            {this.state.error?.message || "An unexpected error occurred while rendering this component."}
          </p>
          <button type="button" className="btn sm primary" onClick={this.handleReset}>
            Retry / Recover
          </button>
        </div>
      );
    }

    return this.props.children;
  }
}
