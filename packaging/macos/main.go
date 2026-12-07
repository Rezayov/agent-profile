// The macOS launcher extracts a bundled Python runtime and runs the CLI.
package main

import (
	"bytes"
	_ "embed"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"syscall"
)

//go:embed runtime.tar.gz
var runtimeArchive []byte

func main() {
	code, err := launch()
	if err != nil {
		fmt.Fprintln(os.Stderr, "agent-profile:", err)
	}
	os.Exit(code)
}

func launch() (int, error) {
	executable, err := os.Executable()
	if err != nil {
		return 1, err
	}
	directory, err := os.MkdirTemp("", "agent-profile-")
	if err != nil {
		return 1, err
	}
	defer os.RemoveAll(directory)

	// The Python process shares the foreground process group and handles Ctrl-C.
	interrupts := make(chan os.Signal, 1)
	signal.Notify(interrupts, os.Interrupt, syscall.SIGQUIT)
	defer signal.Stop(interrupts)
	termination := make(chan os.Signal, 1)
	signal.Notify(termination, syscall.SIGHUP, syscall.SIGTERM)
	defer signal.Stop(termination)

	extract := exec.Command("/usr/bin/tar", "-xzf", "-", "-C", directory)
	extract.Stdin = bytes.NewReader(runtimeArchive)
	extract.Stderr = os.Stderr
	if err := extract.Run(); err != nil {
		return 1, fmt.Errorf("extract the bundled runtime: %w", err)
	}

	args := append([]string{"-I", "-S", "-B", filepath.Join(directory, "app.pyz")}, os.Args[1:]...)
	app := exec.Command(filepath.Join(directory, "bin", "python3"), args...)
	app.Env = append(os.Environ(), "AGENT_PROFILE_EXECUTABLE="+executable)
	app.Stdin, app.Stdout, app.Stderr = os.Stdin, os.Stdout, os.Stderr
	if err := app.Start(); err != nil {
		return 1, fmt.Errorf("start the bundled runtime: %w", err)
	}
	done := make(chan struct{})
	go func() {
		select {
		case sig := <-termination:
			_ = app.Process.Signal(sig)
		case <-done:
		}
	}()
	err = app.Wait()
	close(done)
	var exit *exec.ExitError
	if errors.As(err, &exit) {
		if status, ok := exit.Sys().(syscall.WaitStatus); ok && status.Signaled() {
			return 128 + int(status.Signal()), nil
		}
		return exit.ExitCode(), nil
	}
	if err != nil {
		return 1, err
	}
	return 0, nil
}
