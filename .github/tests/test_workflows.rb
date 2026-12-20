# frozen_string_literal: true

require 'minitest/autorun'
require 'yaml'
require 'open3'
require 'tmpdir'

class WorkflowContractTest < Minitest::Test
  ROOT = File.expand_path('../..', __dir__)
  BUILD_WORKFLOW = File.join(ROOT, '.github', 'workflows', 'flutter-build.yml')
  TAG_WORKFLOW = File.join(ROOT, '.github', 'workflows', 'flutter-tag.yml')
  SYNC_WORKFLOW = File.join(ROOT, '.github', 'workflows', 'sync-latest.yml')
  PREPARE_WORKFLOW = File.join(ROOT, '.github', 'workflows', 'prepare-upstream-snapshot.yml')
  SYNC_RELEASE_ACTION = File.join(ROOT, '.github', 'actions', 'check-latest-release', 'action.yml')
  SYNC_OUTPUT_KEYS = %w[upstream-tag upstream-version local-version sync]
  SOURCE_SHA_REF = '${{ needs.inspect-source.outputs.source-sha }}'
  RELEASE_ACTION = 'softprops/action-gh-release@efb35369e0ad2afab669f228072c1b0d510eae64'

  def setup
    @build = YAML.load_file(BUILD_WORKFLOW)
    @tag = YAML.load_file(TAG_WORKFLOW)
    @prepare = YAML.load_file(PREPARE_WORKFLOW)
    @build_jobs = @build.fetch('jobs')
    @tag_jobs = @tag.fetch('jobs')
  end

  def test_inspect_source_publishes_the_complete_source_contract
    inspect = @build_jobs.fetch('inspect-source')
    expected_outputs = {
      'source-sha' => '${{ steps.inspect.outputs.source-sha }}',
      'version' => '${{ steps.inspect.outputs.version }}',
      'vcpkg-commit' => '${{ steps.inspect.outputs.vcpkg-commit }}',
      'supports-drm' => '${{ steps.inspect.outputs.supports-drm }}',
      'supports-msi-template' => '${{ steps.inspect.outputs.supports-msi-template }}',
      'needs-pam' => '${{ steps.inspect.outputs.needs-pam }}',
      'needs-nasm2' => '${{ steps.inspect.outputs.needs-nasm2 }}'
    }

    assert_equal expected_outputs, inspect.fetch('outputs')
    assert_equal 'write', inspect.dig('permissions', 'contents'),
                 'preflight must be able to create/update the target release before parallel publishers run'
    inspect_step = steps(inspect).find { |step| step['id'] == 'inspect' }
    refute_nil inspect_step
    assert_equal 'syscc/rustdesk/.github/actions/inspect-build-source@main', inspect_step['uses']
    prepare_release = release_steps(inspect).find { |step| step['name'] == 'Prepare release' }
    refute_nil prepare_release
    assert_equal '${{ github.sha }}', prepare_release.dig('with', 'target_commitish'),
                 'the release tag must target a commit in the publishing repository'
  end

  def test_source_jobs_and_release_consumers_directly_need_inspect_source
    source_jobs = @build_jobs.select do |name, job|
      next false if name == 'inspect-source'

      has_source_checkout = checkout_steps(job).any?
      is_nested_bridge = job['uses'] == './.github/workflows/bridge.yml'
      uses_source_outputs = job.fetch('env', {}).values.any? do |value|
        value.to_s.include?('needs.inspect-source.outputs.')
      end
      has_source_checkout || is_nested_bridge || uses_source_outputs
    end

    release_consumers = @build_jobs.select do |name, job|
      name != 'inspect-source' && release_steps(job).any?
    end

    refute_empty source_jobs
    refute_empty release_consumers
    (source_jobs.keys + release_consumers.keys).uniq.each do |name|
      assert_includes needs_for(@build_jobs.fetch(name)), 'inspect-source',
                      "#{name} must directly depend on inspect-source"
    end
  end

  def test_every_selected_source_checkout_uses_inspected_source_sha
    source_jobs = @build_jobs.select do |name, job|
      name != 'inspect-source' && checkout_steps(job).any?
    end

    refute_empty source_jobs
    source_jobs.each do |name, job|
      checkout_steps(job).each do |checkout|
        assert_equal SOURCE_SHA_REF, checkout.dig('with', 'ref'),
                     "#{name} must checkout needs.inspect-source.outputs.source-sha"
      end
    end
  end

  def test_version_and_vcpkg_values_only_come_from_inspect_source_outputs
    global_env = @build.fetch('env')
    refute global_env.key?('VERSION'), 'VERSION must not be globally hardcoded'
    refute global_env.key?('VCPKG_COMMIT_ID'), 'VCPKG_COMMIT_ID must not be globally hardcoded'

    expected = {
      'VERSION' => '${{ needs.inspect-source.outputs.version }}',
      'VCPKG_COMMIT_ID' => '${{ needs.inspect-source.outputs.vcpkg-commit }}'
    }
    @build_jobs.each do |name, job|
      job.fetch('env', {}).each do |key, value|
        next unless expected.key?(key)

        assert_equal expected.fetch(key), value,
                     "#{name}.env.#{key} must use inspect-source output"
      end
    end
  end

  def test_linux_flutter_and_sciter_have_pam_and_safe_asset_mounts
    %w[build-rustdesk-linux].each do |name|
      job = @build_jobs.fetch(name)
      arch_steps = run_on_arch_steps(job)
      refute_empty arch_steps, "#{name} must have a run-on-arch build step"

      arch_steps.each do |step|
        args = step.dig('with', 'dockerRunArgs').to_s
        asset_mounts = args.lines.map(&:strip).select { |line| line.include?('SYSCC_BUILD_ASSETS') && line.include?('--volume') }
        assert_equal 1, asset_mounts.length,
                     "#{name} must have exactly one build-assets volume"
        assert_equal '--volume "${SYSCC_BUILD_ASSETS}:/syscc-build-assets:ro"', asset_mounts.first,
                     "#{name} must mount build assets read-only"
        assert_includes args, '--env "SYSCC_BUILD_ASSETS=/syscc-build-assets"',
                        "#{name} must expose the container asset path"

        commands = step.dig('with', 'run').to_s.lines.map(&:strip).reject do |line|
          line.empty? || line.start_with?('#')
        end
        assert_match(/\Atest -r "\$SYSCC_BUILD_ASSETS\/[^"\n]+"\z/, commands.first.to_s,
                     "#{name} must check the helper before the container build")
        assert_includes step.dig('with', 'install').to_s, 'libpam0g-dev',
                        "#{name} must install PAM development headers"
      end
    end

    sciter = @build_jobs.fetch('build-rustdesk-linux-sciter')
    sciter_arch_steps = run_on_arch_steps(sciter)
    refute_empty sciter_arch_steps
    sciter_arch_steps.each do |step|
      assert_includes step.dig('with', 'install').to_s, 'libpam0g-dev',
                      'build-rustdesk-linux-sciter must install PAM development headers'
    end
  end

  def test_linux_flutter_features_match_build_py_package_contract
    %w[build-rustdesk-linux].each do |name|
      step = run_on_arch_steps(@build_jobs.fetch(name)).find do |candidate|
        candidate.dig('with', 'run').to_s.include?('cargo build --locked --lib')
      end
      refute_nil step, "#{name} must prebuild Cargo before packaging"

      script = step.dig('with', 'run').to_s
      feature_args = '--flutter --hwcodec --unix-file-copy-paste'
      feature_query = script.lines.map(&:strip).find do |line|
        line.start_with?('FEATURES=$(python3 ./build.py ')
      end
      assert_equal "FEATURES=$(python3 ./build.py #{feature_args} --print-features)", feature_query,
                   "#{name} must use the exact build.py feature query options"
      assert_includes script, 'cargo build --locked --lib',
                      "#{name} must build the prebuilt library"
      assert_match(/cargo build --locked --lib(?: \$JOBS)? --features "\$FEATURES" --release/, script,
                   "#{name} Cargo build must use the queried features")
      package_command = script.lines.map(&:strip).find do |line|
        line.start_with?('python3 ./build.py ') && line.include?('--skip-cargo')
      end
      assert_equal "python3 ./build.py #{feature_args} --skip-cargo", package_command,
                   "#{name} must use the exact same build.py options for packaging"
      assert_match(/for want in drm drm-wake;/, script,
                   "#{name} must reject a feature set that omits DRM support")
      refute_match(/python3 \.\/build\.py[^\n]*\s--drm(?:\s|$)/, script,
                   "#{name} must not pass the removed --drm option to build.py")
      refute_match(/python3 \.\/build\.py --help/, script,
                   "#{name} must target the 1.5.4+ CLI without legacy-version probing")
    end
  end

  def test_linux_jobs_prebuild_and_mount_pinned_libdrmtap
    %w[build-rustdesk-linux].each do |name|
      job = @build_jobs.fetch(name)
      build_step = steps(job).find { |step| step['name'] == 'Build libdrmtap' }
      refute_nil build_step, "#{name} must build libdrmtap on the host runner"
      %w[meson ninja-build pkg-config libdrm-dev libegl1-mesa-dev libgles2-mesa-dev].each do |dependency|
        assert_includes build_step.fetch('run'), dependency,
                        "#{name} Build libdrmtap must install #{dependency}"
      end
      assert_includes build_step.fetch('run'), 'b.build_libdrmtap_so()',
                      "#{name} Build libdrmtap must use the source-pinned build helper"

      arch_steps = run_on_arch_steps(job)
      refute_empty arch_steps, "#{name} must have a run-on-arch build step"
      arch_steps.each do |step|
        docker_args = step.dig('with', 'dockerRunArgs').to_s
        container_script = [docker_args, step.dig('with', 'run').to_s].join("\n")
        assert_includes docker_args, '--volume "${PWD}:/workspace"',
                        "#{name} must mount the runner workspace in its container"
        assert_match(/(?:--env "DRMTAP_PREBUILT_DIR=\/workspace\/third_party\/libdrmtap\/build-pkg"|export DRMTAP_PREBUILT_DIR=\/workspace\/third_party\/libdrmtap\/build-pkg)/,
                     container_script,
                     "#{name} must pass DRMTAP_PREBUILT_DIR to the container")
      end
    end
  end

  def test_linux_workflow_has_no_legacy_drm_job_or_unattended_wayland_check
    workflow = File.read(BUILD_WORKFLOW)
    refute_includes workflow, 'build-rustdesk-linux-drm'
    refute_includes workflow, 'unattended-wayland'
  end

  def test_msi_template_paths_are_capability_guarded
    windows = @build_jobs.fetch('build-for-windows-flutter')
    msi_build = steps(windows).find do |step|
      step['name'].to_s.downcase.include?('msi template') && step['run']
    end
    msi_upload = steps(windows).find do |step|
      step['name'].to_s.downcase.include?('msi template') && step['uses'].to_s.start_with?('actions/upload-artifact@')
    end

    refute_nil msi_build
    refute_nil msi_upload
    [msi_build, msi_upload].each do |step|
      assert_capability_guard(step, 'supports-msi-template')
    end

    unsigned = @build_jobs.fetch('publish_unsigned')
    msi_downloads = steps(unsigned).select do |step|
      step['uses'].to_s.start_with?('actions/download-artifact@') &&
        step.dig('with', 'name').to_s.include?('msi-template')
    end
    assert_equal 2, msi_downloads.length, 'both MSI template downloads must be present'
    msi_downloads.each { |step| assert_capability_guard(step, 'supports-msi-template') }
  end

  def test_unsigned_tar_includes_msi_template_only_when_supported
    combine = steps(@build_jobs.fetch('publish_unsigned')).find { |step| step['name'] == 'Combine unsigned app' }
    refute_nil combine
    script = combine.fetch('run')

    conditional_block = script[/if \[\[.*supports-msi-template.*?\nfi/m]
    refute_nil conditional_block, 'MSI template must be appended inside a capability condition'
    assert_includes conditional_block, 'files+=( msi-template )'
    refute_match(/^[ \t]*files=\([^)\n]*\bmsi-template\b/m, script)
    assert_match(/tar czf .*rustdesk-\$\{\{ env\.VERSION \}\}-unsigned\.tar\.gz/, script)
  end

  def test_every_release_action_is_pinned_and_requires_publish_release
    releases = @build_jobs.values.flat_map { |job| release_steps(job) }
    refute_empty releases

    releases.each do |step|
      assert_equal RELEASE_ACTION, step['uses'],
                   "#{step['name'] || 'unnamed release step'} must use the approved release pin"
      condition = step['if'].to_s.gsub('${{', '').gsub('}}', '').strip
      assert publish_release_is_mandatory?(condition),
             "#{step['name'] || 'unnamed release step'} must be blocked when inputs.publish-release is false"
    end
  end

  def test_release_assets_target_a_commit_in_the_publishing_repository
    @build_jobs.each do |name, job|
      release_steps(job).each do |step|
        assert_equal '${{ github.sha }}', step.dig('with', 'target_commitish'),
                     "#{name}.#{step['name'] || step['id']} must target the publishing repository"
      end
    end
  end

  def test_macos_builds_use_supported_native_runners
    macos = @build_jobs.fetch('build-for-macOS')
    assert_equal '${{ matrix.job.os }}', macos.fetch('runs-on')
    runners = macos.fetch('strategy').fetch('matrix').fetch('job').map do |job|
      [job.fetch('target'), job.fetch('os')]
    end.to_h
    assert_equal({
      'x86_64-apple-darwin' => 'macos-26-intel',
      'aarch64-apple-darwin' => 'macos-26'
    }, runners)
  end

  def test_macos_build_runtime_avoids_homebrew_llvm
    macos = @build_jobs.fetch('build-for-macOS')
    runtime = steps(macos).find { |step| step['name'] == 'Install build runtime' }
    refute_nil runtime
    script = runtime.fetch('run')

    [
      [true, ['install create-dmg']],
      [false, ['install create-dmg', 'install pkg-config']]
    ].each do |pkg_config_available, expected_calls|
      Dir.mktmpdir('macos-build-runtime') do |directory|
        bin = File.join(directory, 'bin')
        Dir.mkdir(bin)
        brew = File.join(bin, 'brew')
        File.write(brew, <<~SH)
          #!/bin/sh
          echo "$*" >> "$BREW_LOG"
        SH
        File.chmod(0o755, brew)

        if pkg_config_available
          pkg_config = File.join(bin, 'pkg-config')
          File.write(pkg_config, <<~SH)
            #!/bin/sh
            exit 0
          SH
          File.chmod(0o755, pkg_config)
        end

        log = File.join(directory, 'brew-calls.log')
        _stdout, stderr, status = Open3.capture3(
          { 'PATH' => bin, 'BREW_LOG' => log }, '/bin/bash', '-e', '-c', script
        )
        assert status.success?, "runtime script failed: #{stderr}"

        calls = File.exist?(log) ? File.readlines(log).map(&:chomp) : []
        assert_equal expected_calls, calls,
                     "unexpected brew calls with pkg-config #{pkg_config_available ? 'available' : 'unavailable'}"
      end
    end
  end

  def test_macos_dmg_is_normalized_without_duplicate_architecture
    macos = @build_jobs.fetch('build-for-macOS')
    create_steps = steps(macos).select { |step| step['name'] == 'create unsigned dmg' }
    refute_empty create_steps
    create_steps.each do |step|
      assert_includes step.fetch('run'), 'rustdesk-${{ env.VERSION }}-${{ matrix.job.arch }}.dmg'
    end

    signed_step = steps(macos).find { |step| step['name'] == 'Codesign app and create signed dmg' }
    refute_nil signed_step
    assert_includes signed_step.fetch('run'), 'rustdesk-${{ env.VERSION }}.dmg'

    normalize = steps(macos).find { |step| step['name'] == 'Normalize macOS DMG name' }
    refute_nil normalize
    script = normalize.fetch('run')
    assert_includes script, 'expected="rustdesk-${{ env.VERSION }}-${{ matrix.job.arch }}.dmg"'
    assert_includes script, 'signed="rustdesk-${{ env.VERSION }}.dmg"'
    assert_includes script, 'mv "$signed" "$expected"'
    assert_includes script, 'test -f "$expected"'
    refute_match(/rustdesk\*\?\?\.dmg/, script)

    publish = steps(macos).find { |step| step['name'] == 'Publish DMG package' }
    refute_nil publish
    assert_equal 'rustdesk-${{ env.VERSION }}-${{ matrix.job.arch }}.dmg',
                 publish.dig('with', 'files').to_s.strip
  end

  def test_publish_release_false_cannot_enable_a_release_while_uploading_artifacts
    build_inputs = event_config(@build).fetch('workflow_call').fetch('inputs')
    assert_equal true, build_inputs.fetch('publish-release').fetch('default')

    tag_inputs = event_config(@tag).fetch('workflow_dispatch').fetch('inputs')
    assert_equal true, tag_inputs.fetch('upload-artifact').fetch('default')
    assert_equal true, tag_inputs.fetch('publish-release').fetch('default')

    forwarded_upload = @tag_jobs.fetch('run-flutter-tag-build').dig('with', 'upload-artifact').to_s
    forwarded_publish = @tag_jobs.fetch('run-flutter-tag-build').dig('with', 'publish-release').to_s
    assert_match(/github\.event_name\s*==\s*'push'/, forwarded_upload)
    assert_match(/inputs\.upload-artifact/, forwarded_upload)
    refute_match(/publish-release/, forwarded_upload,
                  'packaging/uploading must remain enabled for an unpublished test')
    assert_match(/inputs\.publish-release/, forwarded_publish)

    @build_jobs.values.flat_map { |job| release_steps(job) }.each do |step|
      condition = step['if'].to_s.gsub('${{', '').gsub('}}', '').strip
      assert publish_release_is_mandatory?(condition)
    end
  end

  def test_tag_entrypoint_honours_upload_tag_and_serializes_the_same_target
    tag_inputs = event_config(@tag).fetch('workflow_dispatch').fetch('inputs')
    assert_equal 'Latest', tag_inputs.fetch('upload-tag').fetch('default')
    assert_equal 'refs/tags/Latest', tag_inputs.fetch('source-ref').fetch('default')

    assert_equal '${{ inputs.upload-tag }}', @build.fetch('env').fetch('TAG_NAME')

    tag_job = @tag_jobs.fetch('run-flutter-tag-build')
    assert_equal 'inherit', tag_job.fetch('secrets')
    assert_includes needs_for(tag_job), 'resolve-latest-release'
    upload_tag = tag_job.dig('with', 'upload-tag').to_s
    assert_match(/github\.event_name\s*==\s*'push'/, upload_tag)
    assert_match(/github\.ref_name/, upload_tag)
    assert_match(/needs\.resolve-latest-release\.outputs\.upload-tag/, upload_tag)
    assert_match(/needs\.resolve-latest-release\.outputs\.source-ref/,
                 tag_job.dig('with', 'source-ref').to_s)

    concurrency = @tag.fetch('concurrency')
    assert_equal false, concurrency.fetch('cancel-in-progress')
    group = concurrency.fetch('group').to_s
    assert_match(/github\.ref_name/, group)
    assert_match(/inputs\.upload-tag/, group)
  end

  def test_tag_entrypoint_resolves_latest_from_the_upstream_stable_release
    resolve = @tag_jobs.fetch('resolve-latest-release')
    assert_nil resolve['if'],
               'a skipped resolve job would also skip run-flutter-tag-build through needs'
    assert_equal '${{ steps.resolve.outputs.source-ref }}', resolve.dig('outputs', 'source-ref')
    assert_equal '${{ steps.resolve.outputs.upload-tag }}', resolve.dig('outputs', 'upload-tag')

    step = steps(resolve).fetch(0)
    assert_equal 'resolve', step['id']
    assert_equal '${{ inputs.source-ref }}', step.dig('env', 'SOURCE_REF')
    assert_equal '${{ inputs.upload-tag }}', step.dig('env', 'UPLOAD_TAG')
    assert_equal 'rustdesk/rustdesk', step.dig('env', 'SOURCE_REPOSITORY')

    script = step['run'].to_s
    assert_match(%r{api\.github\.com/repos/\$SOURCE_REPOSITORY/releases/latest}, script)
    assert_match(/No stable release found/, script)
  end

  def test_generate_sbom_has_upload_and_one_bounded_retry_with_identical_release_inputs
    job = @build_jobs.fetch('generate-sbom')
    sbom_uploads = steps(job).select { |step| step['name'] == 'Upload SBOM artifact' }
    assert_equal 1, sbom_uploads.length
    sbom_upload = sbom_uploads.first
    assert_equal 'inputs.upload-artifact', sbom_upload.fetch('if')
    assert_equal 'actions/upload-artifact@043fb46d1a93c77aae656e7c1c64a875d1fc6a0a', sbom_upload.fetch('uses')
    assert_equal 'rustdesk-sbom', sbom_upload.dig('with', 'name')
    assert_equal 'rustdesk.sbom.json', sbom_upload.dig('with', 'path')
    assert_equal 'error', sbom_upload.dig('with', 'if-no-files-found')

    writers = steps(job).select do |step|
      step['uses'].to_s.start_with?('softprops/action-gh-release@') &&
        step.dig('with', 'files').to_s.strip == 'rustdesk.sbom.json'
    end
    assert_equal 2, writers.length, 'SBOM publication must have one initial writer and one retry only'

    first = writers.find { |step| step['id'] == 'publish-sbom-first' }
    retry_step = writers.find { |step| step['name'] == 'Retry SBOM publication' }
    refute_nil first
    refute_nil retry_step
    assert_equal true, first.fetch('continue-on-error')
    refute retry_step.key?('continue-on-error'), 'the bounded retry must fail the job on a second failure'
    assert_equal first.fetch('uses'), retry_step.fetch('uses')
    assert_equal without_key(first.fetch('with'), 'files'), without_key(retry_step.fetch('with'), 'files'),
                 'the retry must keep the same release target inputs'
    assert_equal first.dig('with', 'files').to_s.strip, retry_step.dig('with', 'files').to_s.strip,
                 'the retry must publish the same SBOM file'

    [first, retry_step].each do |writer|
      condition = writer.fetch('if').to_s
      assert publish_release_is_mandatory?(condition),
             "#{writer['name'] || writer['id']} must hard-gate inputs.publish-release"
      assert_match(/inputs\.publish-release/, condition)
    end
    assert_match(/env\.UPLOAD_ARTIFACT\s*==\s*'true'/, first.fetch('if'))
    assert_match(/inputs\.upload-artifact/, retry_step.fetch('if'))

    wait = steps(job).find { |step| step['name'] == 'Wait before retrying SBOM publication' }
    refute_nil wait
    assert_equal 'sleep 20', wait.fetch('run').to_s.strip
    assert_equal retry_step.fetch('if'), wait.fetch('if')
    assert_match(/steps\.publish-sbom-first\.outcome\s*==\s*'failure'/, wait.fetch('if'))

    first_index = steps(job).index(first)
    wait_index = steps(job).index(wait)
    retry_index = steps(job).index(retry_step)
    assert_equal first_index + 1, wait_index
    assert_equal wait_index + 1, retry_index
  end

  def test_windows_jobs_select_compatible_nasm_between_vcpkg_setup_and_install
    %w[build-for-windows-flutter build-for-windows-sciter].each do |name|
      job = @build_jobs.fetch(name)
      assert_includes needs_for(job), 'inspect-source'

      vcpkg_steps = steps(job).select { |step| step['uses'].to_s.start_with?('lukka/run-vcpkg@') }
      nasm_steps = steps(job).select { |step| step['name'] == 'Select compatible Windows NASM' }
      install_steps = steps(job).select { |step| step['name'] == 'Install vcpkg dependencies' }
      assert_equal 1, vcpkg_steps.length, "#{name} must have one vcpkg setup step"
      assert_equal 1, nasm_steps.length, "#{name} must define one optional NASM selector"
      assert_equal 1, install_steps.length, "#{name} must have one vcpkg install step"

      vcpkg_index = steps(job).index(vcpkg_steps.first)
      nasm_index = steps(job).index(nasm_steps.first)
      install_index = steps(job).index(install_steps.first)
      assert_equal vcpkg_index + 1, nasm_index,
                   "#{name} must select NASM immediately after run-vcpkg"
      assert_equal nasm_index + 1, install_index,
                   "#{name} must verify NASM before installing vcpkg dependencies"

      nasm = nasm_steps.first
      assert_match(/needs\.inspect-source\.outputs\.needs-nasm2\s*==\s*'true'/, nasm.fetch('if'))
      assert_equal 'syscc/rustdesk/.github/actions/setup-windows-nasm@main', nasm.fetch('uses')
      assert_equal '${{ env.VCPKG_ROOT }}', nasm.dig('with', 'vcpkg-root')
      assert_equal '${{ needs.inspect-source.outputs.vcpkg-commit }}', nasm.dig('with', 'expected-commit')

      install_script = install_steps.first.fetch('run')
      assert_match(/needs\.inspect-source\.outputs\.needs-nasm2/, install_script)
      assert_includes install_script, 'where.exe nasm'
      assert_includes install_script, "nasm -v | grep -F 'NASM version 2.16.03'"
    end
  end

  def test_pre_elevate_service_is_enabled_for_release_entrypoints_and_resolved_only_in_windows_prepare_steps
    input = 'pre-elevate-service'
    build_call = event_config(@build).fetch('workflow_call')
    build_input = build_call.fetch('inputs').fetch(input)
    assert_equal 'boolean', build_input.fetch('type')
    assert_equal false, build_input.fetch('default')
    refute build_call.fetch('secrets', {}).key?('PRE_ELEVATE_SERVICE'),
           'the switch must use inherited secrets without an extra declaration'
    refute event_config(@tag).fetch('workflow_dispatch').fetch('inputs').key?(input),
           'the repository secret must replace the manual checkbox'

    {
      TAG_WORKFLOW => @tag_jobs.fetch('run-flutter-tag-build'),
      SYNC_WORKFLOW => sync_jobs.fetch('build-upstream-latest')
    }.each do |path, job|
      assert_equal 'inherit', job.fetch('secrets')
      assert_equal true, job.fetch('with').fetch(input), 'release entrypoints must request portable-service elevation'
      refute_match(/vars\.PRE_ELEVATE_SERVICE/, File.read(path))
      refute_match(/secrets\./, job.fetch('with').to_s,
                   'secrets are not available in reusable workflow call inputs')
    end

    consumers = @build_jobs.select do |_name, job|
      steps(job).any? { |step| step.fetch('with', {}).key?(input) }
    end
    assert_equal %w[build-for-windows-flutter build-for-windows-sciter], consumers.keys
    consumers.each do |name, job|
      prepares = steps(job).select { |step| step.fetch('with', {}).key?(input) }
      assert_equal 1, prepares.length, "#{name} must resolve the switch in exactly one step"
      prepare = prepares.first
      assert_equal 'Prepare syscc build source', prepare.fetch('name')
      assert_equal 'syscc/rustdesk/.github/actions/apply-overrides@main', prepare.fetch('uses')
      assert_equal "${{ inputs.pre-elevate-service || secrets.PRE_ELEVATE_SERVICE == 'true' }}",
                   prepare.dig('with', input),
                   'explicit true must enable independently; unset or misspelled secrets must not enable'
      assert_operator steps(job).index(prepare), :<, steps(job).index { |step| step['name'] == 'Build rustdesk' },
                      "#{name} must apply the default before compilation"
    end
    assert_equal 2, File.read(BUILD_WORKFLOW).scan(/secrets\.PRE_ELEVATE_SERVICE/).length,
                 'only the two Windows prepare steps may read the secret, never pass or print its raw value'

    action = YAML.load_file(File.join(ROOT, '.github', 'actions', 'apply-overrides', 'action.yml'))
    assert_equal 'false', action.dig('inputs', input, 'default')
    apply = action.fetch('runs').fetch('steps').find { |step| step['name'] == 'Apply syscc source changes' }
    assert_equal "inputs.enabled == 'true' || inputs.pre-elevate-service == 'true'", apply.fetch('if')
    assert_equal '${{ inputs.enabled }}', apply.dig('env', 'APPLY_SYSCC_OVERRIDES')
    assert_equal '${{ inputs.pre-elevate-service }}', apply.dig('env', 'PRE_ELEVATE_SERVICE')
  end

  def test_nested_bridge_receives_inspected_sha_and_inherits_secrets
    bridge = @build_jobs.fetch('generate-bridge')
    assert_equal ['inspect-source'], needs_for(@build_jobs.fetch('generate-bridge'))
    assert_equal 'inherit', bridge.fetch('secrets')
    assert_equal SOURCE_SHA_REF, bridge.dig('with', 'source-ref')
  end

  # Upstream sync is the only unattended publisher in this repository.
  def test_sync_workflow_runs_every_twelve_hours_and_stays_manually_triggerable
    workflow = sync_workflow
    assert_equal 'Sync Latest Upstream Stable Release', workflow.fetch('name')

    events = event_config(workflow)
    crons = Array(events.fetch('schedule')).map { |entry| entry.fetch('cron') }
    assert_includes crons, '0 */12 * * *',
                    'the */12 cron is the whole point: an upstream release must be picked up within half a day'
    assert events.key?('workflow_dispatch'),
           'workflow_dispatch must survive so a missed or failed sync can be replayed by hand'
  end

  def test_sync_workflow_grants_write_contents_so_the_reusable_build_can_publish
    assert_equal 'write', sync_workflow.dig('permissions', 'contents'),
                 'flutter-build.yml creates and updates the release with the caller token, so a read-only ' \
                 'workflow-level permission would silently drop the publication the sync just triggered'
  end

  def test_sync_concurrency_serializes_runs_without_cancelling_an_in_flight_build
    concurrency = sync_workflow.fetch('concurrency')
    assert_equal 'sync-latest-upstream-release', concurrency.fetch('group'),
                 'one fixed group keeps two scheduled syncs from racing for the same release tag'
    assert_equal false, concurrency.fetch('cancel-in-progress'),
                 'cancelling would abort a release build that may already own the tag and its assets'
  end

  def test_detect_job_reads_upstream_and_publishes_exactly_the_four_sync_facts
    detect = sync_jobs.fetch('detect-upstream-release')
    assert_equal 'read', detect.dig('permissions', 'contents'),
                 'detection only compares versions; write access belongs to the job that actually publishes'

    expected_outputs = {
      'upstream-tag' => '${{ steps.check.outputs.upstream-tag }}',
      'upstream-version' => '${{ steps.check.outputs.upstream-version }}',
      'local-version' => '${{ steps.check.outputs.local-version }}',
      'sync' => '${{ steps.check.outputs.sync }}'
    }
    assert_equal expected_outputs, detect.fetch('outputs'),
                 'these four outputs are the only evidence the build job sees; dropping or renaming one ' \
                 'would let the build run without knowing what to sync'

    check = steps(detect).find { |step| step['id'] == 'check' }
    refute_nil check, 'the detection step must keep id check, otherwise every output above resolves to empty'
    assert_equal 'syscc/rustdesk/.github/actions/check-latest-release@main', check['uses']
    assert_equal 'rustdesk/rustdesk', check.dig('with', 'upstream-repository'),
                 'the upstream side of the comparison must be the official repository'
    assert_equal '${{ github.repository }}', check.dig('with', 'local-repository'),
                 'the local side must be the publishing repository, not a hardcoded fork'
  end

  # A rename on either side leaves needs.detect-upstream-release.outputs.sync
  # empty, which makes the build guard false and silently disables every
  # scheduled sync, so the two output name sets are a locked contract.
  def test_sync_release_action_outputs_match_the_detect_job_consumed_outputs
    action = YAML.load_file(SYNC_RELEASE_ACTION)
    action_outputs = action.fetch('outputs')
    assert_equal SYNC_OUTPUT_KEYS.sort, action_outputs.keys.sort,
                 'check-latest-release must expose exactly the four outputs the sync workflow consumes'

    consumed = sync_jobs.fetch('detect-upstream-release').fetch('outputs')
    assert_equal SYNC_OUTPUT_KEYS.sort, consumed.keys.sort,
                 'detect-upstream-release must publish exactly the four outputs the action exposes'

    action_outputs.each do |name, output|
      assert_equal "${{ steps.check.outputs.#{name} }}", output.fetch('value'),
                   "check-latest-release must forward output #{name} from the check step unchanged"
    end

    check_step = action.fetch('runs').fetch('steps').find { |step| step['id'] == 'check' }
    refute_nil check_step,
               'every output above reads steps.check.outputs, so a renamed action step id would empty them all'
  end

  def test_build_job_serializes_with_builds_publishing_the_same_tag
    concurrency = sync_jobs.fetch('build-upstream-latest').fetch('concurrency')
    assert_equal 'flutter-release-${{ needs.detect-upstream-release.outputs.upstream-version }}',
                 concurrency.fetch('group'),
                 'the group must use the normalized version, which is the tag the build publishes; ' \
                 'using the raw upstream tag would stop serializing when upstream prefixes a v'
    assert_equal false, concurrency.fetch('cancel-in-progress'),
                 'a queued sync must not cancel a build that already owns the release assets'
  end

  def test_build_job_runs_only_when_detection_reports_a_gap
    build = sync_jobs.fetch('build-upstream-latest')
    assert_equal ['detect-upstream-release'], needs_for(build)
    assert_equal "${{ needs.detect-upstream-release.outputs.sync == 'true' }}", build['if'],
                 'without this guard every 12-hour run would rebuild and republish the version already released'
  end

  def test_build_job_prepares_and_pushes_a_fixed_upstream_snapshot
    build = sync_jobs.fetch('build-upstream-latest')
    assert_equal './.github/workflows/prepare-upstream-snapshot.yml', build['uses'],
                 'sync must prepare a snapshot instead of using the copied local build matrix'
    assert_equal 'inherit', build['secrets'],
                 'the snapshot needs server configuration and SNAPSHOT_TOKEN through inherited secrets'

    forwarded = build.fetch('with')
    assert_equal '${{ needs.detect-upstream-release.outputs.upstream-tag }}', forwarded['source-tag']
    assert_match(%r{^syscc-build/\$\{\{ needs\.detect-upstream-release\.outputs\.upstream-version \}\}-\$\{\{ github\.run_id \}\}$},
                 forwarded['snapshot-ref'])
    assert_equal true, forwarded['apply-syscc-overrides']
    assert_equal true, forwarded['apply-hbb-overrides']
    assert_equal true, forwarded['pre-elevate-service']
    assert_equal true, forwarded['upload-artifact']
    assert_equal '${{ needs.detect-upstream-release.outputs.upstream-version }}', forwarded['upload-tag']
    assert_equal true, forwarded['publish-release']
    assert_equal true, forwarded['push-snapshot']
    assert_equal true, forwarded['dispatch-build']
  end

  def test_snapshot_dispatch_defaults_to_latest_and_runs_full_publish_pipeline
    dispatch = event_config(@prepare).fetch('workflow_dispatch')
    inputs = dispatch.fetch('inputs')
    assert_equal ['source-tag'], inputs.keys
    assert_equal 'Latest', inputs.fetch('source-tag').fetch('default')
    assert_match(/Latest resolves the newest non-draft, non-prerelease release/, inputs.fetch('source-tag').fetch('description'))

    resolve = @prepare.fetch('jobs').fetch('prepare').fetch('steps').find do |step|
      step['name'] == 'Resolve Latest upstream stable tag'
    end
    refute_nil resolve
    assert_includes resolve.fetch('run'), 'https://api.github.com/repos/$SOURCE_REPOSITORY/releases/latest'
    assert_includes resolve.fetch('run'), '.draft == false and .prerelease == false'
    assert_includes resolve.fetch('run'), 'upload_tag="$source_tag"'

    prepare = @prepare.fetch('jobs').fetch('prepare').fetch('steps').find do |step|
      step['name'] == 'Prepare upstream snapshot'
    end
    env = prepare.fetch('env')
    assert_equal '${{ steps.resolve.outputs.source_tag }}', env.fetch('SOURCE_TAG')
    assert_equal '${{ steps.resolve.outputs.upload_tag }}', env.fetch('UPLOAD_TAG')
    assert_equal "${{ inputs.snapshot-ref || format('syscc-build/{0}-{1}', steps.resolve.outputs.source_tag, github.run_id) }}", env.fetch('SNAPSHOT_REF')
    assert_equal "${{ github.event_name == 'workflow_dispatch' && startsWith(github.workflow_ref, format('{0}/.github/workflows/prepare-upstream-snapshot.yml@', github.repository)) }}", env.fetch('MANUAL_BUILD')
    %w[APPLY_SYSCC_OVERRIDES APPLY_HBB_OVERRIDES PRE_ELEVATE_SERVICE UPLOAD_ARTIFACT PUBLISH_RELEASE DISPATCH_BUILD PUSH_SNAPSHOT].each do |name|
      assert_equal "${{ inputs.#{name.downcase.tr('_', '-')} }}", env.fetch(name)
      assert_includes prepare.fetch('run'), "[[ \"$MANUAL_BUILD\" == \"true\" || \"$#{name}\" == \"true\" ]]"
    end
  end
  def test_snapshot_preparer_exposes_reusable_workflow_contract
    call = event_config(@prepare).fetch('workflow_call')
    inputs = call.fetch('inputs')
    %w[source-tag snapshot-ref apply-syscc-overrides apply-hbb-overrides upload-artifact upload-tag publish-release push-snapshot dispatch-build].each do |name|
      assert inputs.key?(name), "snapshot workflow_call must expose #{name}"
    end
    assert_equal false, inputs.fetch('pre-elevate-service').fetch('default')

    checkout = @prepare.fetch('jobs').fetch('prepare').fetch('steps').find do |step|
      step['name'] == 'Checkout syscc build helpers'
    end
    assert_equal 'actions/checkout@34e114876b0b11c390a56381ad16ebd13914f8d5', checkout.fetch('uses')
  end

  def test_snapshot_prepare_passes_publish_flags_only_when_enabled
    prepare = @prepare.fetch('jobs').fetch('prepare').fetch('steps').find { |step| step['id'] == 'snapshot' }
    script = %q{python3() { printf '%s\n' "$@"; }} + "\n" + prepare.fetch('run')
    env = prepare.fetch('env').transform_values { '' }.merge(
      'GITHUB_WORKSPACE' => ROOT, 'RUNNER_TEMP' => '/tmp',
      'SOURCE_TAG' => '1.5.5', 'UPLOAD_TAG' => '1.5.5'
    )
    flags = %w[--apply-syscc-overrides --apply-hbb-overrides --pre-elevate-service --upload-artifact --publish-release --push --dispatch]
    manual, error, status = Open3.capture3(env.merge('MANUAL_BUILD' => 'true'), 'bash', '-c', script)
    assert status.success?, error
    assert_equal flags, manual.lines.map(&:chomp).last(flags.length)

    reusable, error, status = Open3.capture3(env.merge('MANUAL_BUILD' => 'false', 'PUBLISH_RELEASE' => 'false', 'UPLOAD_ARTIFACT' => 'true'), 'bash', '-c', script)
    assert status.success?, error
    assert_equal ['--upload-artifact'], reusable.lines.map(&:chomp) & flags
  end

  def test_snapshot_cleanup_only_targets_completed_same_repo_snapshot_pushes
    workflow = YAML.load_file(File.join(ROOT, '.github', 'workflows', 'cleanup-upstream-snapshot.yml'))
    trigger = event_config(workflow).fetch('workflow_run')
    assert_equal ['completed'], trigger.fetch('types')
    assert_equal ['syscc-build/**'], trigger.fetch('branches')
    assert_equal ['Syscc upstream snapshot build', 'Flutter Tag Build'], trigger.fetch('workflows')
    assert_equal({}, workflow.fetch('permissions'))

    job = workflow.fetch('jobs').fetch('delete-snapshot')
    assert_equal({ 'contents' => 'write' }, job.fetch('permissions'))
    assert_equal [
      "github.event.workflow_run.event == 'push'",
      "github.event.workflow_run.path == '.github/workflows/flutter-tag.yml'",
      "github.event.workflow_run.display_title == 'RustDesk upstream snapshot build'",
      'github.event.workflow_run.head_repository.id == github.event.repository.id',
      "startsWith(github.event.workflow_run.head_branch, 'syscc-build/')"
    ], job.fetch('if').split(' && ')
    assert_equal 1, steps(job).length
    cleanup = steps(job).first
    refute cleanup.key?('uses')
    assert_equal '${{ github.event.workflow_run.head_branch }}', cleanup.fetch('env').fetch('SNAPSHOT_BRANCH')
    assert_equal '${{ github.event.workflow_run.head_sha }}', cleanup.fetch('env').fetch('SNAPSHOT_SHA')
    assert_includes cleanup.fetch('run'), 'git push --force-with-lease="$ref:$SNAPSHOT_SHA"'
  end

  def test_snapshot_cleanup_deletes_exact_ref_and_keeps_moved_and_non_snapshot_refs
    workflow = YAML.load_file(File.join(ROOT, '.github', 'workflows', 'cleanup-upstream-snapshot.yml'))
    script = steps(workflow.fetch('jobs').fetch('delete-snapshot')).first.fetch('run')
    Dir.mktmpdir do |dir|
      repo = File.join(dir, 'fixture.git')
      git = lambda do |*args, input: ''|
        output, error, status = Open3.capture3('git', *args, chdir: dir, stdin_data: input)
        assert status.success?, error
        output.strip
      end
      git.call('init', '--quiet', '--bare', repo)
      tree = git.call('--git-dir', repo, 'mktree')
      identity = ['--git-dir', repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid']
      sha = git.call(*identity, 'commit-tree', tree, '-m', 'snapshot')
      moved_sha = git.call(*identity, 'commit-tree', tree, '-p', sha, '-m', 'moved')
      git.call('--git-dir', repo, 'symbolic-ref', 'HEAD', 'refs/heads/main')
      { 'main' => sha, 'syscc-build/1.5.5-test' => sha, 'syscc-build/1.5.5-moved' => moved_sha }.each do |branch, tip|
        git.call('--git-dir', repo, 'update-ref', "refs/heads/#{branch}", tip)
      end
      env = { 'RUNNER_TEMP' => dir, 'GITHUB_SERVER_URL' => dir, 'GITHUB_REPOSITORY' => 'fixture',
              'GH_TOKEN' => 'test-only', 'SNAPSHOT_SHA' => sha }
      { 'syscc-build/1.5.5-test' => true, 'syscc-build/1.5.5-moved' => true,
        'syscc-build/1.5.5-missing' => true, 'main' => false }.each do |branch, expected|
        _, error, status = Open3.capture3(env.merge('SNAPSHOT_BRANCH' => branch), 'bash', '-c', script)
        assert_equal expected, status.success?, error
      end
      assert_equal ['refs/heads/main', 'refs/heads/syscc-build/1.5.5-moved'],
                   git.call('--git-dir', repo, 'for-each-ref', '--format=%(refname)').lines.map(&:chomp)
      assert_equal moved_sha, git.call('--git-dir', repo, 'rev-parse', 'refs/heads/syscc-build/1.5.5-moved')
    end
  end

  def test_windows_unzip_prerequisite_and_i686_usbmmidd_extraction_contract
    flutter_job = @build_jobs.fetch('build-for-windows-flutter')
    unzip_steps = steps(flutter_job).select { |step| step['name'] == 'Ensure unzip is available for Flutter' }
    assert_equal 1, unzip_steps.length
    step = unzip_steps.first
    assert_equal 'bash', step['shell']
    run = step['run'].to_s
    assert_includes run, 'command -v unzip'
    assert_includes run, 'choco install unzip --yes --no-progress'
    assert_includes run, 'C:/ProgramData/chocolatey/bin" >> "$GITHUB_PATH"'
    flutter_index = steps(flutter_job).index(unzip_steps.first)
    install_index =
      steps(flutter_job).index(steps(flutter_job).find { |s| s['name'] == 'Install flutter' })
    assert_operator flutter_index, :<, install_index, 'unzip prerequisite must run before Install flutter'

    sciter_job = @build_jobs.fetch('build-for-windows-sciter')
    sciter_runs = steps(sciter_job).flat_map { |s| Array(s['run']) }.join("
")
    assert_includes sciter_runs, "pwsh -NoProfile -NonInteractive -Command 'Expand-Archive usbmmidd_v2.zip -DestinationPath .'"
    refute_match(/unzip usbmmidd_v2\.zip/, sciter_runs, 'i686 must not extract usbmmidd_v2.zip with bare unzip')
    curl_index = sciter_runs.index('curl -LJ -o ./usbmmidd_v2.zip')
    expand_index = sciter_runs.index("Expand-Archive usbmmidd_v2.zip")
    sha_index = sciter_runs.index('629b51e9944762bae73948171c65d09a79595cf4c771a82ebc003fbba5b24f51')
    assert curl_index && expand_index
    assert_operator curl_index, :<, expand_index, 'usbmmidd_v2.zip download must precede extraction'
    if sha_index
      assert_operator sha_index, :<, expand_index, 'usbmmidd_v2.zip must be extracted only after the SHA256 check'
    end
    assert_includes sciter_runs, 'rm -rf ./usbmmidd_v2/deviceinstaller.exe ./usbmmidd_v2/usbmmidd.bat'
  end

  def test_build_download_hash_pins_precede_asset_use
    syft = steps(@build_jobs.fetch('generate-sbom'))
    install_syft = syft.find { |step| step['name'] == 'Install Syft' }
    refute_nil install_syft
    assert_equal 1, [install_syft.key?('run'), install_syft.key?('uses')].count(true)
    syft_run = install_syft.fetch('run')
    assert_match(%r{/releases/download/v1\.42\.3/syft_1\.42\.3_linux_amd64\.tar\.gz}, syft_run)
    assert_includes syft_run, '0d6be741479eddd2c8644a288990c04f3df0d609bbc1599a005532a9dff63509'
    assert_operator syft_run.index('sha256sum -c -'), :<, syft_run.index('tar -xzf')
    assert_includes syft_run, '"$RUNNER_TEMP/syft" >> "$GITHUB_PATH"'

    windows = steps(@build_jobs.fetch('build-for-windows-flutter'))
    engine = windows.find { |step| step['name'] == 'Replace engine with rustdesk custom flutter engine' }
    engine_script = engine.fetch('run')
    assert_match(/windows-x64-release\.zip: SHA-256 mismatch/, engine_script)
    assert_match(/rolling URL will fail closed.*refresh SHA-256 only after review/, engine_script)
    assert_includes engine_script, 'ec8cabf36ee4ff24c8d98de25b00e70781eb03876265aee84d0fe554a110036e'
    assert_operator engine_script.index('Invoke-WebRequest'), :<, engine_script.index('Get-FileHash')
    assert_operator engine_script.index('Get-FileHash'), :<, engine_script.index('Expand-Archive')

    flutter_build = windows.find { |step| step['name'] == 'Build rustdesk' }.fetch('run')
    shared_hash = @build.fetch('env').fetch('USBMMIDD_V2_SHA256')
    assert_equal 1, flutter_build.scan('${{ env.USBMMIDD_V2_SHA256 }}').length
    assert_operator flutter_build.index('Invoke-WebRequest -Uri https://github.com/rustdesk-org/rdev/releases/download/usbmmidd_v2'), :<, flutter_build.index('Get-FileHash')
    assert_operator flutter_build.index('Get-FileHash'), :<, flutter_build.index('Expand-Archive')
    assert_equal '629b51e9944762bae73948171c65d09a79595cf4c771a82ebc003fbba5b24f51', shared_hash

    sciter_steps = steps(@build_jobs.fetch('build-for-windows-sciter'))
    sciter_build = sciter_steps.find { |step| step['name'] == 'Build rustdesk' }.fetch('run')
    assert_match(/echo "\$\{\{ env\.USBMMIDD_V2_SHA256 \}\}  \.\/usbmmidd_v2\.zip" \| sha256sum -c -/, sciter_build)
    assert_includes sciter_build, '285f3e6a051a7c61845cd7e4d2120781b6bdf411239f70a85c65b38a52d38f28'
    assert_operator sciter_build.index('curl -LJ -o ./Release/sciter.dll'), :<, sciter_build.index('sha256sum -c -')
    assert_operator sciter_build.index('sha256sum -c -'), :<, sciter_build.index('echo "output_folder=./Release"')
    usbmmidd_download = sciter_build.index('curl -LJ -o ./usbmmidd_v2.zip')
    usbmmidd_hash = sciter_build.index('sha256sum -c -', usbmmidd_download)
    assert_operator usbmmidd_download, :<, usbmmidd_hash
    assert_operator usbmmidd_hash, :<, sciter_build.index('Expand-Archive usbmmidd_v2.zip')
    assert_includes sciter_build, "pwsh -NoProfile -NonInteractive -Command 'Expand-Archive usbmmidd_v2.zip -DestinationPath .'"

    driver_build = flutter_build
    assert_includes driver_build, %q{$checksum_driver = 'c4cf4d3b48c4d9079b243edc43bb1db03b076282bc259c9f49883e9db20fa8b5'}
    assert_includes driver_build, %q{$checksum_adapter = 'e90e5d52c8807b4c6293c78a52479338715e0bf396b1b34802777b8c452e6781'}
    %w[rustdesk_printer_driver_v4-1.4.zip printer_driver_adapter.zip].each do |archive|
      download = driver_build.index("-OutFile #{archive}")
      checksum = driver_build.index("Get-FileHash -Path #{archive}")
      extraction = driver_build.index("Expand-Archive #{archive}")
      assert download && checksum && extraction, "#{archive} must be downloaded, checked, then extracted"
      assert_operator download, :<, checksum
      assert_operator checksum, :<, extraction
    end
    assert_includes driver_build, '::warning::Printer driver ZIP SHA-256 mismatch'
    assert_includes driver_build, '::warning::Printer driver adapter SHA-256 mismatch'
    assert_includes driver_build, '::warning::Printer driver download or extraction failed'

    macos = steps(@build_jobs.fetch('build-for-macOS'))
    rcodesign = macos.find { |step| step['name'] == 'Install rcodesign tool' }.fetch('run')
    assert_includes rcodesign, '7031ee75ca2a55c558071701078517c05d959e012dd87833ac6b4a23c5ff52b9'
    assert_operator rcodesign.index('wget'), :<, rcodesign.index('shasum -a 256 -c -')
    assert_operator rcodesign.index('shasum -a 256 -c -'), :<, rcodesign.index('tar -zxvf')
    nasm = macos.find { |step| step['name'] == 'Install NASM' }.fetch('run')
    assert_includes nasm, '0d29bcd8a5fc617333f4549c7c1f93d1866a4a0915c40359e0a8585bb1a5aa75'
    assert_operator nasm.index('wget'), :<, nasm.index('shasum -a 256 -c -')
    assert_operator nasm.index('shasum -a 256 -c -'), :<, nasm.index('unzip')

    linux_run = run_on_arch_steps(@build_jobs.fetch('build-rustdesk-linux')).first.dig('with', 'run')
    assert_includes linux_run, 'rust-1.75.0-x86_64-unknown-linux-gnu) RUST_SHA256='
    assert_includes linux_run, 'rust-1.75.0-aarch64-unknown-linux-gnu) RUST_SHA256='
    assert_includes linux_run, '473978b6f8ff216389f9e89315211c6b683cf95a966196e7914b46e8cf0d74f6'
    assert_includes linux_run, '30828cd904fcfb47f1ac43627c7033c903889ea4aca538f53dcafbb3744a9a73'
    assert_includes linux_run, 'a7c82f551a9eae018e078f6bb186171e5a77920d35a3d75a61d9a593d0a9e4ae'
    assert_operator linux_run.index('sha256sum -c -'), :<, linux_run.index('tar -zxvf rust.tar.gz')
    assert_operator linux_run.index('sha256sum -c -'), :<, linux_run.index('tar xf flutter_linux_')
    flutter_hash_check = linux_run.index('sha256sum -c -', linux_run.index('wget https://storage.googleapis.com/'))
    assert_operator linux_run.index('3.24.5) FLUTTER_SHA256='), :<, flutter_hash_check
    assert_operator flutter_hash_check, :<, linux_run.index('tar xf flutter_linux_')
    assert_includes linux_run, '3.24.5) ELINUX_COMMIT='
    assert_includes linux_run, 'ac5e8387cdeadece7ed747d99da24d02adb354a6'
    assert_includes linux_run, 'git reset --hard "${ELINUX_COMMIT:?no pinned flutter-elinux commit for this FLUTTER_VERSION}"'
    assert_includes linux_run, 'git reset --hard "${ELINUX_COMMIT:?no pinned flutter-elinux commit for this FLUTTER_VERSION}"'

    sciter_install = run_on_arch_steps(@build_jobs.fetch('build-rustdesk-linux-sciter')).first.dig('with', 'install')
    assert_includes sciter_install, '3.29.7) CMAKE_COMMIT='
    assert_includes sciter_install, '928571f3c25637ed7d38fb100b3966ce1e2ab51f'
    assert_operator sciter_install.index('git clone --depth 1 https://github.com/kitware/cmake'), :<, sciter_install.index('CMAKE_COMMIT=')
    assert_operator sciter_install.index('CMAKE_COMMIT='), :<, sciter_install.index('git -C /tmp/cmake rev-parse HEAD')
    assert_operator sciter_install.index('git -C /tmp/cmake rev-parse HEAD'), :<, sciter_install.index('./bootstrap')
    assert_includes sciter_install, 'rust-1.75.0-armv7-unknown-linux-gnueabihf) RUST_SHA256='
    assert_includes sciter_install, 'nasm_${{ env.SCITER_NASM_DEBVERSION }}_${{ matrix.job.deb_arch }}.deb'
    assert_includes sciter_install, 'nasm_2.15.05-1_amd64) NASM_SHA256='
    assert_includes sciter_install, 'nasm_2.15.05-1_armhf) NASM_SHA256='
    assert_includes sciter_install, 'bd876a75f72040d96be2fb882770b16b482ac0ab15d7e3ad24e6d25b7c74bcf7'
    assert_includes sciter_install, 'c860caec653b865d5b83359452d97b11f1b3ba5b18b07cac554cf72550b3bfc9'
    assert_includes sciter_install, 'b75ac48595c6029e043f72c32024a1d7c5d18a54b57aca2e61a2114c7019a8a6'
    nasm_download = sciter_install.index('wget --output-document nasm.deb')
    nasm_checksum = sciter_install.index('sha256sum -c -', nasm_download)
    assert_operator nasm_download, :<, nasm_checksum
    assert_operator nasm_checksum, :<, sciter_install.index('dpkg -i nasm.deb')
  end

  private

  # Loaded lazily so the existing workflow tests still run before this file lands.
  def sync_workflow
    @sync ||= YAML.load_file(SYNC_WORKFLOW)
  end

  def sync_jobs
    sync_workflow.fetch('jobs')
  end

  def event_config(workflow)
    workflow['on'] || workflow[true] || workflow.fetch('on')
  end

  def steps(job)
    job.fetch('steps', [])
  end

  def without_key(hash, key)
    copy = hash.dup
    copy.delete(key)
    copy
  end

  def shell_lines(script)
    script.to_s.lines.map(&:strip).reject do |line|
      line.empty? || line.start_with?('#')
    end
  end

  def checkout_steps(job)
    steps(job).select { |step| step['uses'].to_s.start_with?('actions/checkout@') }
  end

  def release_steps(job)
    steps(job).select { |step| step['uses'].to_s.start_with?('softprops/action-gh-release@') }
  end

  def run_on_arch_steps(job)
    steps(job).select { |step| step['uses'].to_s.start_with?('rustdesk-org/run-on-arch-action@') }
  end

  def needs_for(job)
    value = job['needs']
    value.nil? ? [] : (value.is_a?(Array) ? value : [value])
  end

  def assert_capability_guard(step, capability)
    condition = step['if'].to_s
    assert_match(/needs\.inspect-source\.outputs\[?\.?#{Regexp.escape(capability)}\]?\s*==\s*'true'/, condition,
                 "#{step['name'] || 'step'} must require #{capability}")
  end

  def publish_release_is_mandatory?(condition)
    expression = strip_outer_parentheses(condition)
    return true if expression == 'inputs.publish-release'

    alternatives = split_top_level(expression, '||')
    return alternatives.all? { |branch| publish_release_is_mandatory?(branch) } if alternatives.length > 1

    terms = split_top_level(expression, '&&')
    return false if terms.length == 1

    terms.any? { |term| publish_release_is_mandatory?(term) }
  end

  def split_top_level(expression, operator)
    parts = []
    depth = 0
    start = 0
    index = 0

    while index < expression.length
      character = expression[index]
      depth += 1 if character == '('
      depth -= 1 if character == ')'
      if depth.zero? && expression[index, operator.length] == operator
        parts << expression[start...index]
        start = index + operator.length
        index += operator.length
      else
        index += 1
      end
    end

    parts << expression[start..-1]
    parts
  end

  def strip_outer_parentheses(expression)
    result = expression.to_s.strip
    loop do
      break unless result.start_with?('(') && result.end_with?(')')

      depth = 0
      closing_index = nil
      result.each_char.with_index do |character, index|
        depth += 1 if character == '('
        depth -= 1 if character == ')'
        if depth.zero?
          closing_index = index
          break
        end
      end
      break unless closing_index == result.length - 1

      result = result[1...-1].strip
    end
    result
  end
end
