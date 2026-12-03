import { describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { TokenPrompt } from '../components/TokenPrompt';
import { getDaemonToken } from '../services/api';

describe('TokenPrompt', () => {
  it('saves a pasted token to localStorage', async () => {
    const onChange = vi.fn();
    render(<TokenPrompt onTokenChange={onChange} />);
    await userEvent.type(screen.getByPlaceholderText(/DAEMON_API_TOKEN/), 'secret-xyz{Enter}');
    expect(getDaemonToken()).toBe('secret-xyz');
    expect(screen.getByText(/token configured/i)).toBeInTheDocument();
    expect(onChange).toHaveBeenLastCalledWith(true);
  });

  it('clears a stored token', async () => {
    localStorage.setItem('musicstream.daemonToken', 'old');
    render(<TokenPrompt />);
    await userEvent.click(screen.getByRole('button', { name: 'Clear' }));
    expect(getDaemonToken()).toBeNull();
    expect(screen.getByPlaceholderText(/DAEMON_API_TOKEN/)).toBeInTheDocument();
  });
});
