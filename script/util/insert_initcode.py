import argparse
import hashlib
import os
import json
import re
import sys
import textwrap
import logging
from typing import Dict, List, Tuple, Optional, Any, Set, Match

# --- Constants ---
# File suffixes
DEPLOYER_SUFFIX = "Deployer.sol"
JSON_SUFFIX = ".json"
SOL_SUFFIX = ".sol"

# JSON Keys (common ones)
BYTECODE_KEY = "bytecode"
OBJECT_KEY = "object"
LINK_REFS_KEY = "linkReferences"
METADATA_KEY = "metadata"
SETTINGS_KEY = "settings"
COMPILER_KEY = "compiler"
COMPILATION_TARGET_KEY = "compilationTarget"
OPTIMIZER_KEY = "optimizer"
RUNS_KEY = "runs"
ENABLED_KEY = "enabled"
VIA_IR_KEY = "viaIR"
EVM_VERSION_KEY = "evmVersion"
VERSION_KEY = "version"

# Deployers whose initcode() is intentionally not generated from the current source build,
# keyed by path relative to the deployers directory. Both insert and --check skip them and log
# the reason.
FROZEN_DEPLOYERS: Dict[str, str] = {
    "universal-router/SwapProxyDeployer.sol": (
        "canonical CREATE2 address is locked to the standalone universal-router build "
        "(bytecode_hash = ipfs), which this repo's bytecode_hash = none build cannot reproduce"
    ),
    "v2-core/UniswapV2FactoryDeployer.sol": (
        "deploy() uses the frozen legacyInitcode(); initcode() cannot be reproduced because "
        "solc 0.5.16 ignores bytecode_hash = none and its metadata hash depends on the checkout path"
    ),
    # The three below hold the creation code of builds that are deployed. Their submodules track
    # upstream, which has moved on to code this repo has not deployed, so regenerating would change
    # what Deploy-all ships. Each reason names the upstream commit and the contracts commit the
    # creation code was generated at. To ship a newer build, remove the entry and its hash and
    # regenerate the deployer in the same change.
    "universal-router/UniversalRouterDeployer.sol": (
        "holds the UniversalRouter 2.2.0 creation code (universal-router 64027f3, generated at "
        "contracts a289d31), deployed as UniversalRouter#v2.2; the pinned source is the 2.3.0 release"
    ),
    "v4-periphery/PositionManagerDeployer.sol": (
        "holds the PositionManager creation code deployed to HyperEVM and Elysium (v4-periphery "
        "3245c3c, generated at contracts e59f730); the pinned source has later CalldataDecoder, "
        "Actions and DeltaResolver changes that are not deployed"
    ),
    "v4-periphery/V4QuoterDeployer.sol": (
        "holds the creation code of the deployed msgSender-capable V4Quoter (v4-periphery 444c526, "
        "generated at contracts 64ba612); the pinned source has later V4Quoter and CalldataDecoder "
        "changes that are not deployed"
    ),
}

# sha256 of the creation code bytes each frozen deployer must hold, so --check still catches an
# accidental edit to a deployer it does not compare against the build
FROZEN_INITCODE_SHA256: Dict[str, str] = {
    "universal-router/UniversalRouterDeployer.sol": (
        "42ca2fda3ca248d4cef699fa1e26d961678e0933dafbf4fa1abfc08bb8a9e67f"
    ),
    "v4-periphery/PositionManagerDeployer.sol": (
        "8c8ee9410640a75bd0d09231e32f54e6c2e86856ac7354b031ef45a4a43ea2bc"
    ),
    "v4-periphery/V4QuoterDeployer.sol": (
        "29ffb53dab4ac40f76f726b061529f0f130790c2a4f44b810f27c6fb315bba4b"
    ),
}

# --- Pre-compiled Regex Patterns ---

# Pattern to find the initcode function in Solidity source
INITCODE_FUNC_PATTERN = re.compile(
    r"""
    (^\s*function\s+initcode\s*\([^)]*\)\s+internal\s+pure\s+returns\s*\(\s*bytes\s+memory\s*\)\s*\{\s*\n) # Group 1: Function definition start
    .*?                                                                                                    # Non-greedy match for the function body
    (\})                                                                                                   # Group 2: Closing brace
    """,
    flags=re.DOTALL | re.VERBOSE | re.MULTILINE,
)

# Splits an initcode() function into its parameter list and body, for the --check comparison
INITCODE_PARTS_PATTERN = re.compile(
    r"function\s+initcode\s*\(([^)]*)\)[^{]*\{(.*)\}", flags=re.DOTALL
)

# Hex literals inside an initcode() body
HEX_LITERAL_PATTERN = re.compile(r"hex'([0-9a-fA-F]*)'")

# Pattern to extract the source contract path from deployer comments
SRC_PATH_PATTERN = re.compile(
    r"@notice This initcode is generated from the following contract:\s*\* - Source Contract: (.+)"
)

# Patterns to extract optional filter values from deployer comments
FILTER_PATTERNS = {
    "solc": re.compile(r"\* -\s+solc:\s*(\S+)"),
    "optimizer_runs": re.compile(r"\* -\s+optimizer_runs:\s*(\d+)"),
    "via_ir": re.compile(
        r"\* -\s+via_ir:\s*(true|false)", re.IGNORECASE
    ),  # Allow True/False case-insensitive
    "evm_version": re.compile(r"\* -\s+evm_version:\s*(\S+)"),
}

# Basic validation for library address placeholders in bytecode
# Example: __$0123456789abcdef0123456789abcdef01$__
BYTECODE_PLACEHOLDER_PATTERN = re.compile(r"^__\$[0-9a-fA-F]{34}\$__$")

# --- Logging Configuration ---
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

# --- Core Logic Functions ---


def update_initcode_in_file(sol_file_path: str, updated_initcode_function: str) -> None:
    """
    Replaces the initcode() function in a Solidity file with the provided code.

    Args:
        sol_file_path: Path to the Solidity deployer file.
        updated_initcode_function: The new initcode function code (including signature and body).

    Raises:
        RuntimeError: If file cannot be read/written or if replacement fails.
        ValueError: If the initcode function signature is not found.
    """
    try:
        with open(sol_file_path, "r", encoding="utf-8") as sol_file:
            content: str = sol_file.read()

        match = INITCODE_FUNC_PATTERN.search(content)
        if not match:
            raise ValueError(
                f"Could not find standard initcode() function signature in {sol_file_path}"
            )

        updated_content = INITCODE_FUNC_PATTERN.sub(
            updated_initcode_function,
            content,
            count=1,  # Replace only the first occurrence
        )

        with open(sol_file_path, "w", encoding="utf-8") as sol_file:
            sol_file.write(updated_content)

    except FileNotFoundError:
        logging.error(f"Solidity file not found: {sol_file_path}")
        raise RuntimeError(f"Solidity file not found: {sol_file_path}")
    except Exception as e:
        logging.error(f"Error updating initcode in {sol_file_path}: {e}")
        raise RuntimeError(f"Error updating initcode in {sol_file_path}: {e}")


def generate_solidity_initcode_function(json_file_path: str) -> str:
    """
    Generates the Solidity initcode() function code string from a JSON artifact.
    Handles bytecode linking by creating function parameters for linked libraries.

    Args:
        json_file_path: Path to the compiler output JSON file.

    Returns:
        A string containing the complete Solidity initcode() function.

    Raises:
        ValueError: If JSON format is invalid, placeholder format is incorrect, or expected keys missing.
        RuntimeError: If file cannot be read or processed.
    """
    try:
        with open(json_file_path, "r", encoding="utf-8") as json_file:
            json_data: Dict[str, Any] = json.load(json_file)

        if BYTECODE_KEY not in json_data or OBJECT_KEY not in json_data[BYTECODE_KEY]:
            raise ValueError(
                f"Missing '{BYTECODE_KEY}.{OBJECT_KEY}' in JSON file: {json_file_path}"
            )

        bytecode: str = json_data[BYTECODE_KEY][OBJECT_KEY]
        # Remove '0x' prefix if present
        if bytecode.startswith("0x"):
            bytecode = bytecode[2:]

        link_references: Dict[str, Any] = json_data[BYTECODE_KEY].get(LINK_REFS_KEY, {})
        solidity_parts: List[str] = []
        parameter_names: Set[str] = set()
        current_pos: int = 0

        if not link_references:
            # No link references, use the bytecode directly in a single string return
            generated_code = f"""\
            function initcode() internal pure returns (bytes memory) {{
                return hex'{bytecode}';
            }}"""
        else:
            # Process link references if they exist
            # Flatten and sort link references by start position for correct processing
            sorted_links: List[Tuple[int, int, str]] = []
            for file_links in link_references.values():
                for contract_name, locations in file_links.items():
                    for loc in locations:
                        # Store start (in hex chars), length (in hex chars), and contract name
                        sorted_links.append(
                            (loc["start"] * 2, loc["length"] * 2, contract_name)
                        )

            sorted_links.sort(key=lambda x: x[0])  # Sort by start position

            for start, length, contract_name in sorted_links:
                placeholder = bytecode[start : start + length]

                # Validation for placeholder format
                if not BYTECODE_PLACEHOLDER_PATTERN.match(placeholder):
                    raise ValueError(
                        f"Invalid placeholder format found in {json_file_path} at position {start // 2}: {placeholder}"
                    )

                # Add the bytecode segment before the placeholder
                if start > current_pos:
                    solidity_parts.append(f"hex'{bytecode[current_pos:start]}'")

                # Add the address parameter
                address_param_name = f"{contract_name}"
                solidity_parts.append(address_param_name)
                parameter_names.add(f"address {address_param_name}")

                current_pos = start + length  # Move position after the placeholder

            # Add the remaining part of the bytecode after the last placeholder
            if current_pos < len(bytecode):
                solidity_parts.append(f"hex'{bytecode[current_pos:]}'")

            # Prepare function parameters list
            parameters_str = ", ".join(parameter_names)

            # Use abi.encodePacked to join all parts together
            concat_code = "abi.encodePacked(" + ", ".join(solidity_parts) + ")"

            generated_code = f"""\
            function initcode({parameters_str}) internal pure returns (bytes memory) {{
                return {concat_code};
            }}"""

        # Return the code block, correctly dedented
        return textwrap.dedent(generated_code)

    except FileNotFoundError:
        logging.error(f"JSON artifact file not found: {json_file_path}")
        raise RuntimeError(f"JSON artifact file not found: {json_file_path}")
    except json.JSONDecodeError as e:
        logging.error(f"Error decoding JSON file {json_file_path}: {e}")
        raise RuntimeError(f"Error decoding JSON file {json_file_path}: {e}")
    except KeyError as e:
        logging.error(f"Missing expected key {e} in JSON file: {json_file_path}")
        raise ValueError(f"Missing expected key {e} in JSON file: {json_file_path}")
    except Exception as e:
        logging.error(f"Error generating initcode from {json_file_path}: {e}")
        raise RuntimeError(f"Error generating initcode from {json_file_path}: {e}")


# --- Filtering and Searching Functions ---


def check_filters_match(json_data: Dict[str, Any], filters: Dict[str, Any]) -> bool:
    """
    Checks if the JSON metadata matches the provided filters.

    Args:
        json_data: The loaded JSON data from the artifact file.
        filters: A dictionary of filters to apply (e.g., {'solc': '0.8.20'}).

    Returns:
        True if all specified filters match, False otherwise.
    """
    metadata: Dict[str, Any] = json_data.get(METADATA_KEY, {})
    settings: Dict[str, Any] = metadata.get(SETTINGS_KEY, {})
    compiler_info: Dict[str, Any] = metadata.get(COMPILER_KEY, {})

    # Check solc version (exact match before '+commit')
    if "solc" in filters:
        json_solc_full: Optional[str] = compiler_info.get(VERSION_KEY)
        if not json_solc_full:
            return False
        json_solc_base = json_solc_full.split("+")[0]
        if json_solc_base != filters["solc"]:
            return False

    # Check optimizer runs
    if "optimizer_runs" in filters:
        json_optimizer: Dict[str, Any] = settings.get(OPTIMIZER_KEY, {})
        json_runs: Optional[int] = json_optimizer.get(RUNS_KEY)
        json_optimizer_enabled: bool = json_optimizer.get(ENABLED_KEY, False)
        # Optimizer must be enabled AND runs must match
        if not json_optimizer_enabled or json_runs != filters["optimizer_runs"]:
            return False

    # Check viaIR
    if "via_ir" in filters:
        # Defaults to False if 'viaIR' key is missing in JSON
        json_via_ir: bool = settings.get(VIA_IR_KEY, False)
        if json_via_ir != filters["via_ir"]:
            return False

    # Check EVM version (case-insensitive comparison)
    if "evm_version" in filters:
        json_evm: Optional[str] = settings.get(EVM_VERSION_KEY)
        if not json_evm or json_evm.lower() != str(filters["evm_version"]).lower():
            return False

    # All specified filters passed
    return True


def search_matching_initcode_json(
    json_directory: str,
    class_name_prefix: str,
    src_file_path_target: str,
    filters: Dict[str, Any],
) -> str:
    """
    Searches recursively for a unique JSON artifact matching criteria.

    Args:
        json_directory: Directory to search for JSON files.
        class_name_prefix: Expected starting part of the JSON filename (e.g., "MyContract.").
        src_file_path_target: Expected source contract path in metadata.settings.compilationTarget.
        filters: Dictionary of additional metadata filters to apply.

    Returns:
        The absolute path to the uniquely matching JSON file.

    Raises:
        ValueError: If zero or more than one JSON file matches the criteria.
        RuntimeError: If there's an error reading or processing a JSON file.
    """
    potential_matches: List[Dict[str, Any]] = []  # Store {'path': str, 'data': dict}

    logging.debug(
        f"Searching in '{json_directory}' for JSON files starting with '{class_name_prefix}'..."
    )

    for json_root, _, json_files in os.walk(json_directory):
        for json_file in json_files:
            # Check if filename starts with prefix and ends with .json
            if json_file.startswith(class_name_prefix) and json_file.endswith(
                JSON_SUFFIX
            ):
                json_file_path = os.path.join(json_root, json_file)
                logging.debug(f"Checking potential match: {json_file_path}")
                try:
                    with open(json_file_path, "r", encoding="utf-8") as f:
                        data: Dict[str, Any] = json.load(f)

                    # Check 1: compilationTarget source path must match
                    metadata = data.get(METADATA_KEY, {})
                    settings = metadata.get(SETTINGS_KEY, {})
                    compilation_target = settings.get(COMPILATION_TARGET_KEY, {})
                    actual_src_path = next(iter(compilation_target), None)

                    if actual_src_path == src_file_path_target:
                        logging.debug(f"  Source path match: '{actual_src_path}'")
                        potential_matches.append({"path": json_file_path, "data": data})
                    else:
                        logging.debug(
                            f"  Source path mismatch (Expected: '{src_file_path_target}', Found: '{actual_src_path}')"
                        )

                except json.JSONDecodeError:
                    logging.warning(f"Skipping invalid JSON file: {json_file_path}")
                    continue
                except Exception as e:
                    logging.error(f"Error processing JSON file {json_file_path}: {e}")
                    raise RuntimeError(
                        f"Error processing JSON file {json_file_path}: {e}"
                    )

    # Check 2: Apply filters to the potential matches
    if not potential_matches:
        raise ValueError(
            f"No JSON file found starting with '{class_name_prefix}' and having source path "
            f"'{src_file_path_target}' in {COMPILATION_TARGET_KEY} within '{json_directory}'."
        )

    logging.debug(
        f"Found {len(potential_matches)} potential matches based on prefix and source path. Applying filters..."
    )

    matching_files: List[str] = []
    filter_str = f"Filters: {filters}" if filters else "No additional filters."

    for match in potential_matches:
        if check_filters_match(match["data"], filters):
            logging.debug(f"  Match passes filters: {match['path']}")
            matching_files.append(match["path"])
        else:
            logging.debug(f"  Match fails filters: {match['path']}")

    # Final Check: Ensure exactly one match
    if len(matching_files) == 0:
        potential_paths = [p["path"] for p in potential_matches]
        raise ValueError(
            f"No JSON file matched all criteria for prefix '{class_name_prefix}'.\n"
            f"  Source Path: '{src_file_path_target}'\n"
            f"  {filter_str}\n"
            f"  Potential candidates checked (based on prefix and source path): {potential_paths}"
        )
    elif len(matching_files) > 1:
        raise ValueError(
            f"Multiple JSON files matched criteria for prefix '{class_name_prefix}'.\n"
            f"  Source Path: '{src_file_path_target}'\n"
            f"  {filter_str}\n"
            f"  Matching files found: {matching_files}"
        )
    else:
        # Exactly one match found
        return matching_files[0]


def extract_deployer_metadata(deployer_file_path: str) -> Dict[str, Any]:
    """
    Extracts source contract path and optional filters from deployer comments.

    Args:
        deployer_file_path: Path to the deployer Solidity file.

    Returns:
        {'src_path': str, 'filters': dict}
              Filters dict contains parsed optional filters found in comments.

    Raises:
        ValueError: If the mandatory source contract path comment is not found or filter parsing fails.
        RuntimeError: If the file cannot be read.
    """
    metadata: Dict[str, Any] = {"src_path": None, "filters": {}}
    try:
        with open(deployer_file_path, "r", encoding="utf-8") as f:
            content = f.read()

        # Mandatory: Source Contract Path
        src_match = SRC_PATH_PATTERN.search(content)
        if src_match:
            metadata["src_path"] = src_match.group(1).strip()
        else:
            raise ValueError(
                f"Required comment '@notice ... - Source Contract: ...' not found in {deployer_file_path}."
            )

        # Optional Filters
        for key, pattern in FILTER_PATTERNS.items():
            match = pattern.search(content)
            if match:
                value_str = match.group(1).strip()
                try:
                    # Type conversion for specific keys
                    if key == "optimizer_runs":
                        metadata["filters"][key] = int(value_str)
                    elif key == "via_ir":
                        metadata["filters"][key] = value_str.lower() == "true"
                    else:  # solc, evm_version are strings
                        metadata["filters"][key] = value_str
                except ValueError as e:
                    raise ValueError(
                        f"Invalid value format for filter '{key}' ('{value_str}') in {deployer_file_path}: {e}"
                    )

        return metadata

    except FileNotFoundError:
        logging.error(f"Deployer file not found: {deployer_file_path}")
        raise RuntimeError(f"Deployer file not found: {deployer_file_path}")
    except Exception as e:
        logging.error(f"Error processing metadata in {deployer_file_path}: {e}")
        raise RuntimeError(f"Error processing metadata in {deployer_file_path}: {e}")


# --- Main Processing Logic ---


def read_initcode_function(sol_file_path: str) -> str:
    """Returns the initcode() function currently in a deployer file."""
    with open(sol_file_path, "r", encoding="utf-8") as sol_file:
        match = INITCODE_FUNC_PATTERN.search(sol_file.read())
    if not match:
        raise ValueError(
            f"Could not find standard initcode() function signature in {sol_file_path}"
        )
    return match.group(0)


def canonical_initcode(function_code: str) -> Tuple[frozenset, str]:
    """
    Reduces an initcode() function to (parameter set, body without whitespace and with
    lowercase hex), so a forge-fmt'd deployer compares equal to freshly generated code.
    Parameters are a set because generate_solidity_initcode_function does not order them
    deterministically.
    """
    match = INITCODE_PARTS_PATTERN.search(function_code)
    if not match:
        raise ValueError("Could not parse initcode() function")
    params = frozenset(
        " ".join(param.split()) for param in match.group(1).split(",") if param.strip()
    )
    body = re.sub(r"\s+", "", match.group(2))
    # hex digit case does not change the bytes
    body = HEX_LITERAL_PATTERN.sub(lambda m: f"hex'{m.group(1).lower()}'", body)
    return params, body


def describe_mismatch(current_function: str, expected_function: str) -> str:
    """Summarises how two initcode() functions differ, by their concatenated hex literals."""
    current_hex = "".join(HEX_LITERAL_PATTERN.findall(current_function)).lower()
    expected_hex = "".join(HEX_LITERAL_PATTERN.findall(expected_function)).lower()
    first_diff = next(
        (
            i // 2
            for i in range(0, min(len(current_hex), len(expected_hex)), 2)
            if current_hex[i : i + 2] != expected_hex[i : i + 2]
        ),
        min(len(current_hex), len(expected_hex)) // 2,
    )
    return (
        f"deployer has {len(current_hex) // 2} bytes, build has {len(expected_hex) // 2} bytes, "
        f"first difference at byte {first_diff}"
    )


def frozen_initcode_matches(sol_file_path: str, expected_sha256: str) -> bool:
    """Whether the creation code in a frozen deployer's initcode() still hashes to the pinned value."""
    initcode_hex = "".join(HEX_LITERAL_PATTERN.findall(read_initcode_function(sol_file_path)))
    actual_sha256 = hashlib.sha256(bytes.fromhex(initcode_hex)).hexdigest()
    if actual_sha256 != expected_sha256:
        logging.error(
            f"  - frozen initcode sha256 is {actual_sha256}, expected {expected_sha256}"
        )
        return False
    return True


def process_deployer_file(
    deployer_file_path: str, json_directory: str, check: bool = False
) -> bool:
    """
    Processes a single deployer file: extracts metadata, finds matching JSON,
    generates new initcode, and updates the deployer file. With check=True the file
    is left untouched and the return value says whether its initcode matches the build.

    Raises exceptions from underlying functions on failure.
    """
    logging.info(f"Processing Deployer: {os.path.relpath(deployer_file_path)}")

    # 1. Extract metadata (source path and filters) from Deployer comments
    deployer_meta = extract_deployer_metadata(deployer_file_path)
    src_file_path = deployer_meta["src_path"]
    filters = deployer_meta["filters"]
    logging.info(f"  - Specified Source Contract: {src_file_path}")
    if filters:
        logging.info(f"  - Specified Filters: {filters}")
    else:
        logging.info("  - No additional filters specified.")

    # 2. Derive class name prefix from source file path
    base_name = os.path.basename(src_file_path)
    if base_name.endswith(SOL_SUFFIX):
        class_name_prefix = base_name[: -len(SOL_SUFFIX)] + "."
    else:
        # Handle cases where source path might not end with .sol (unlikely but safer)
        class_name_prefix = base_name + "."
        logging.warning(
            f"Source file path '{src_file_path}' does not end with '{SOL_SUFFIX}'. Using '{class_name_prefix}' as prefix."
        )

    logging.info(f"  - Expecting JSON filename starting with: '{class_name_prefix}'")

    # 3. Search for the unique matching JSON artifact
    logging.info(f"  - Searching for matching JSON in '{json_directory}'...")
    matching_json_path = search_matching_initcode_json(
        json_directory, class_name_prefix, src_file_path, filters
    )
    logging.info(
        f"  - Found unique matching JSON: {os.path.relpath(matching_json_path)}"
    )

    # 4. Generate the new initcode() function code from the JSON
    logging.info("  - Generating new initcode function...")
    updated_initcode_function = generate_solidity_initcode_function(matching_json_path)
    logging.debug(
        f"  - Generated code:\n{textwrap.indent(updated_initcode_function, '    ')}"
    )

    if check:
        current_initcode_function = read_initcode_function(deployer_file_path)
        if canonical_initcode(current_initcode_function) == canonical_initcode(
            updated_initcode_function
        ):
            logging.info("  ✅ initcode matches the current build.")
            return True
        logging.error(
            "  ❌ initcode does not match the current build: "
            + describe_mismatch(current_initcode_function, updated_initcode_function)
        )
        return False

    # 5. Update the initcode() function in the deployer file
    logging.info("  - Updating initcode in deployer file...")
    update_initcode_in_file(deployer_file_path, updated_initcode_function)

    logging.info(
        f"  ✅ Successfully updated initcode for {os.path.basename(deployer_file_path)}."
    )
    return True


def process_directory(
    src_directory: str, json_directory: str, check: bool = False
) -> Tuple[int, int]:
    """
    Walks through the source directory, finds deployer files, and processes them.
    With check=True, deployers whose initcode does not match the build count as errors.

    Returns:
        Tuple[int, int]: (processed_count, error_count)
    """
    processed_count = 0
    error_count = 0
    processed_files: List[str] = []
    error_files: Dict[str, str] = {}  # Store filename -> error message
    skipped_files: List[str] = []

    for root, dirs, files in os.walk(src_directory):
        # Skip hidden directories (like .git, .vscode, etc.) more robustly
        dirs[:] = [d for d in dirs if not d.startswith(".")]

        for file in files:
            # Process only files ending with the deployer suffix
            if file.endswith(DEPLOYER_SUFFIX):
                deployer_file_path = os.path.join(root, file)
                relative_path = os.path.relpath(deployer_file_path, src_directory)
                # <package>/<name>Deployer.sol, so a run on one package directory still matches
                deployer_key = "/".join(
                    os.path.abspath(deployer_file_path).split(os.sep)[-2:]
                )
                skip_reason = FROZEN_DEPLOYERS.get(deployer_key)
                if skip_reason:
                    logging.info(f"Skipping {relative_path}: {skip_reason}")
                    expected_sha256 = FROZEN_INITCODE_SHA256.get(deployer_key)
                    if expected_sha256 and not frozen_initcode_matches(
                        deployer_file_path, expected_sha256
                    ):
                        error_count += 1
                        error_files[relative_path] = (
                            "frozen initcode differs from its pinned sha256 in "
                            "FROZEN_INITCODE_SHA256; revert the edit, or to ship a new build "
                            "remove the entry and regenerate"
                        )
                    logging.info("-" * 60)
                    skipped_files.append(relative_path)
                    continue
                try:
                    if process_deployer_file(deployer_file_path, json_directory, check):
                        processed_count += 1
                        processed_files.append(relative_path)
                    else:
                        error_count += 1
                        error_files[relative_path] = (
                            "initcode differs from the build, regenerate it with "
                            "`forge build && python3 script/util/insert_initcode.py "
                            "src/briefcase/deployers out && forge fmt src/briefcase/deployers`"
                        )
                except (ValueError, RuntimeError) as e:
                    # Catch errors specific to processing logic (already logged in functions)
                    logging.error(f"❌ FAILED processing {relative_path}: {e}")
                    error_count += 1
                    error_files[relative_path] = str(e)
                except Exception as e:
                    # Catch unexpected errors
                    logging.exception(
                        f"❌ UNEXPECTED ERROR processing {relative_path}: {e}"
                    )  # Includes traceback
                    error_count += 1
                    error_files[relative_path] = f"Unexpected error: {e}"
                finally:
                    logging.info("-" * 60)  # Separator between files

    # --- Final Summary ---
    logging.info("Script finished.")
    logging.info(f"Successfully processed: {processed_count} Deployer files.")
    if processed_files:
        logging.debug("Processed files:\n - " + "\n - ".join(processed_files))

    if skipped_files:
        logging.info(f"Skipped deployers: {', '.join(skipped_files)}")
    logging.info(f"Errors encountered: {error_count}")
    if error_files:
        logging.error("Files with errors:")
        for fname, err in error_files.items():
            logging.error(f" - {fname}: {err}")
    logging.info("-" * 60)

    return processed_count, error_count


# --- Script Entry Point ---
if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Insert build initcode into briefcase deployers, or check that it is current."
    )
    parser.add_argument("src_dir", help="directory containing the *Deployer.sol files")
    parser.add_argument("json_dir", help="forge artifacts directory (out)")
    parser.add_argument(
        "--check",
        action="store_true",
        help="do not modify deployers; exit 1 if any initcode differs from the build",
    )
    args = parser.parse_args()

    src_dir = args.src_dir
    json_dir = args.json_dir

    if not os.path.isdir(src_dir):
        logging.critical(
            f"Error: Source directory not found or is not a directory: {src_dir}"
        )
        sys.exit(1)
    if not os.path.isdir(json_dir):
        logging.critical(
            f"Error: JSON directory not found or is not a directory: {json_dir}"
        )
        sys.exit(1)

    logging.info("-" * 60)
    logging.info(f"Scanning source directory for deployers: {src_dir}")
    logging.info(f"Searching for JSON artifacts in:        {json_dir}")
    if args.check:
        logging.info("Check mode: deployers are compared, not modified")
    logging.info("-" * 60)

    processed_count, error_count = process_directory(src_dir, json_dir, args.check)
    if args.check and processed_count == 0:
        # a check that compared nothing must not pass
        logging.critical(f"Error: no deployers were checked under {src_dir}")
        sys.exit(1)
    if error_count > 0:
        sys.exit(1)
    else:
        sys.exit(0)
