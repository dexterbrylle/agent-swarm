class AgentSwarm < Formula
  include Language::Python::Virtualenv

  desc "Coordinate multi-agent coding missions with replayable evidence"
  homepage "https://agent-swarm.dexterbrylle.com/"
  url "https://github.com/dexterbrylle/agent-swarm/archive/refs/tags/v0.5.0.tar.gz"
  sha256 "83411106ef261f9947378b50cf985b5e18f0eeb59e3a547873e9337345e6be92"
  license "MIT"

  depends_on "python@3.13"

  def install
    venv = virtualenv_create(libexec, "python3.13")
    # Explicit because the default varies by Homebrew version, and the build needs setuptools.
    venv.pip_install_and_link buildpath, build_isolation: true
    # asw links skills through this opt path so the links survive `brew upgrade`.
    (pkgshare/"skills").install "src/asw/data/skills/agent-swarm-skill"
  end

  test do
    assert_equal "asw #{version}\n", shell_output("#{bin}/asw --version")
    assert_equal "agent-swarm #{version}\n", shell_output("#{bin}/agent-swarm --version")

    system bin/"asw", "install-skills", "--home", testpath
    link = testpath/".claude/skills/agent-swarm-skill"
    assert_equal opt_pkgshare/"skills/agent-swarm-skill", link.readlink
    assert_path_exists link/"SKILL.md"
  end
end
