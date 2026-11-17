def add_capture_arguments(parser):
    parser.add_argument("--year", required=True, type=int)
    parser.add_argument("--type", required=True, choices=("spring", "fall"))
    parser.add_argument(
        "--job",
        action="append",
        dest="jobs",
        help="Source-specific acquisition job; repeat to select jobs. Discovery dependencies remain source-owned.",
    )
    parser.add_argument("--max-per-second", type=float, default=5)
